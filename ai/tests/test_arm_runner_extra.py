"""Дополнительные тесты ARM-раннера (arm_runner.py).

Покрывают ветки, не задеваемые основными сценариями из test_arm.py:
хелперы отчётов/сообщений, управление прогонами без живого job,
single-run worker (включая evict), подготовку/циклы batch, обработку
пары, отладку промтов, снапшоты, карвинг кода и DL-поллинг.

Тесты не меняют production-код и существующие тесты.
"""

from __future__ import annotations

import os
import threading
from datetime import timedelta
import time
import uuid
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from ai.models import (
    AIRequestLog,
    AIModelTestResult,
    AIModelTestRun,
    ExternalDLAccount,
    ProgrammingLanguage,
    Prompt,
    Task,
    Topic,
)


def _make_job(run_id, **overrides):
    now_ts = time.time()
    job = {
        "run_id": run_id,
        "run_type": AIModelTestRun.RUN_TYPE_BATCH,
        "status": "running",
        "error_message": "",
        "total_models": 1,
        "total_pairs": 1,
        "completed_pairs": 0,
        "completed_models": 0,
        "current_model_key": "M",
        "current_model_title": "Model",
        "current_task_node_id": "",
        "current_task_name": "",
        "model_progress": [],
        "results": [],
        "report": None,
        "log_lines": [],
        "created_at_ts": now_ts,
        "updated_at_ts": now_ts,
    }
    job.update(overrides)
    return job


class _ArmFixtureMixin:
    """Общая обвязка: пользователь, язык, тема, задача, промпт."""

    def _make_fixture(self):
        suffix = uuid.uuid4().hex[:8]
        self.user = get_user_model().objects.create_user(
            username=f"arm_extra_{suffix}", password="x",
        )
        self.lang = ProgrammingLanguage.objects.create(
            language_name=f"PascalExtra_{suffix}",
        )
        self.topic = Topic.objects.create(
            topic_name_ru=f"ТемаExtra_{suffix}", programming_language=self.lang,
        )
        self.task = Task.objects.create(
            node_id=900000 + int(uuid.uuid4().hex[:5], 16),
            task_id=800000 + int(uuid.uuid4().hex[:5], 16),
            name="TaskExtra",
            statement="Сложите a и b",
            topic=self.topic,
            programming_language=self.lang,
            file_extension=".pas",
        )
        self.prompt = Prompt.objects.create(
            prompt_name_ru="ПромптExtra",
            prompt_text_ru="ПРОМПТ: {message}",
            prompt_text_en="PROMPT: {message}",
            prompt_text_fr="PROMPT: {message}",
            owner=self.user,
            programming_language=self.lang,
            topic=self.topic,
        )

    def _make_run(self, **overrides):
        values = {
            "run_id": uuid.uuid4().hex,
            "run_type": AIModelTestRun.RUN_TYPE_BATCH,
            "user": self.user,
            "status": AIModelTestRun.STATUS_RUNNING,
            "started_at": timezone.now(),
            "total_models": 1,
            "run_params": {},
        }
        values.update(overrides)
        return AIModelTestRun.objects.create(**values)


class ArmHelperExtraTests(SimpleTestCase):
    """Чистые хелперы: извлечение ответа, сообщения, отчёты, промежуточная сводка."""

    def test_prune_old_jobs_removes_only_stale_terminal_jobs(self):
        from ai.runners import arm_runner

        now_ts = 10_000.0
        old_terminal = {"status": "completed", "updated_at_ts": now_ts - 7 * 3600}
        recent_terminal = {"status": "failed", "updated_at_ts": now_ts - 3600}
        old_running = {"status": "running", "updated_at_ts": now_ts - 8 * 3600}
        no_ts = {"status": "completed"}  # updated_at_ts отсутствует → now_ts
        data = {
            "old-done": old_terminal,
            "recent-fail": recent_terminal,
            "old-run": old_running,
            "no-ts": no_ts,
        }
        with patch.object(arm_runner, "_jobs", data):
            arm_runner._prune_old_jobs(now_ts)
        self.assertNotIn("old-done", data)
        self.assertIn("recent-fail", data)
        self.assertIn("old-run", data)
        self.assertIn("no-ts", data)

    def test_response_extractors_handle_short_and_non_tuple_values(self):
        from ai.runners import arm_runner

        self.assertEqual(arm_runner._extract_model_response(("text", "7")), ("text", 7))
        self.assertEqual(arm_runner._extract_model_response(()), ("", 0))
        self.assertEqual(arm_runner._extract_model_response(("only",)), ("only", 0))
        self.assertEqual(arm_runner._extract_model_response(None), ("", 0))
        self.assertEqual(arm_runner._extract_model_response("raw"), ("raw", 0))
        self.assertEqual(arm_runner._extract_prompt_tokens(("a", 1, False, False)), 0)
        self.assertEqual(
            arm_runner._extract_prompt_tokens(("a", 1, False, False, "42")), 42,
        )
        self.assertFalse(arm_runner._is_model_error(("a", 1)))
        self.assertFalse(arm_runner._is_model_error("not tuple"))
        self.assertTrue(arm_runner._is_model_error(("a", 1, 1)))
        self.assertFalse(arm_runner._response_cut_flag(("a", 1, False)))
        self.assertTrue(arm_runner._response_cut_flag(("a", 1, False, 1)))
        self.assertFalse(arm_runner._response_cut_flag("x"))
        self.assertEqual(arm_runner._to_int("bad", 5), 5)
        self.assertEqual(arm_runner._to_float("bad", 1.5), 1.5)

    def test_build_batch_memory_block_variants_and_limit(self):
        from ai.runners import arm_runner

        self.assertEqual(arm_runner._build_batch_memory_block([]), "")
        entries = [
            {"task_name": "", "topic_name": "Тема", "solved": True},
            {"task_name": "T1", "topic_name": "", "solved": False,
             "failure_reason_label": "Не выкушен код"},
            {"task_name": "T2", "topic_name": "", "solved": False},
            {"task_name": "T3", "topic_name": "", "solved": True},
            {"task_name": "T4", "topic_name": "", "solved": True},
            {"task_name": "T5", "topic_name": "", "solved": True},
        ]
        en = arm_runner._build_batch_memory_block(entries, "English")
        lines = en.splitlines()
        # Заголовок + не более 5 строк опыта (последние 5 записей).
        self.assertEqual(len(lines), 6)
        self.assertIn("— solved", en)
        self.assertIn("not solved: Не выкушен код", en)
        # Самая первая запись (пустое имя) вытеснена лимитом 5.
        self.assertNotIn("- — solved", en)
        ru = arm_runner._build_batch_memory_block(entries)
        self.assertIn("не решена: Не выкушен код", ru)

    def test_build_fewshot_block_empty_and_truncated(self):
        from ai.runners import arm_runner

        self.assertEqual(arm_runner._build_fewshot_block(None), "")
        self.assertEqual(
            arm_runner._build_fewshot_block(SimpleNamespace(code="   ")), "",
        )
        long_code = "x" * (arm_runner._FEWSHOT_MAX_CHARS + 50)
        block = arm_runner._build_fewshot_block(SimpleNamespace(code=long_code))
        self.assertIn("~~~", block)
        self.assertIn("\n…\n~~~", block)
        self.assertLess(len(block), len(long_code) + 400)

    def test_inject_solve_context_empty_marker_present_and_absent(self):
        from ai.runners import arm_runner

        marker = arm_runner._OUTPUT_FENCE_INSTRUCTION["en"]
        self.assertEqual(arm_runner._inject_solve_context("msg", "  "), "msg")
        with_marker = "before\n" + marker + "\nafter"
        injected = arm_runner._inject_solve_context(with_marker, "CTX")
        self.assertIn("CTX", injected)
        self.assertGreaterEqual(injected.index(marker), injected.index("CTX"))
        no_marker = arm_runner._inject_solve_context("plain", "CTX")
        self.assertEqual(no_marker, "plain\n\nCTX")

    def test_solve_cache_prefix_returns_empty_on_exception(self):
        from ai.runners import arm_runner

        with patch.object(
            arm_runner, "_build_solve_message", side_effect=RuntimeError("boom"),
        ):
            self.assertEqual(
                arm_runner._solve_cache_prefix("Pascal", "T", "Русский", None), "",
            )

    def test_log_batch_cache_groups_low_pct_and_overflow(self):
        from ai.runners import arm_runner

        groups = {}
        for idx in range(7):
            groups[idx] = {
                "count": 10 - idx,
                "prefix_len": 1 if idx == 0 else 90,
                "message_chars": 100 * (10 - idx),
                "prompt_name": f"P{idx}" if idx else "",
            }
        logged = []
        with patch.object(arm_runner, "_append_run_log", lambda rid, text: logged.append((rid, text))):
            arm_runner._log_batch_cache_groups("run-1", groups)
        # 5 групп + строка «…и ещё 2»; группа с низким pct получает подсказку.
        self.assertEqual(len(logged), 6)
        self.assertIn("условие задачи стоит рано", logged[0][1])
        self.assertIn("без промпта", logged[0][1])
        self.assertIn("…и ещё 2 групп", logged[-1][1])

    def test_batch_solve_message_fallbacks_and_prompt_object(self):
        from ai.runners import arm_runner

        captured = {}

        class _Prompt:
            def get_effective_text(self, *args, **kwargs):
                captured["args"] = args
                return "CUSTOM {message}"

        msg = arm_runner._build_solve_message(
            "условие", "Pascal", "Тема", "Русский", prompt_id=1, prompt=_Prompt(),
        )
        self.assertIn("CUSTOM", msg)
        self.assertIn("Task statement:\nусловие", msg)
        self.assertEqual(captured["args"][3], "условие")
        # Без промпта — базовая инструкция.
        basic = arm_runner._build_solve_message("условие", "Pascal", "Тема")
        self.assertIn("Solve the programming problem in Pascal", basic)
        self.assertIn("Task statement: условие", basic)

    def test_topic_bucket_helpers_and_topics_used(self):
        from ai.runners import arm_runner

        self.assertEqual(arm_runner._topic_bucket_key({"topic_id": None}), "")
        self.assertEqual(arm_runner._topic_bucket_key({"topic_id": 5}), "5")
        self.assertEqual(
            arm_runner._topic_bucket_label({"topic_name": " Тема "}), "Тема",
        )
        self.assertEqual(
            arm_runner._topic_bucket_label({"tree_path": "Курс\\Папка\\Задача"}),
            "Папка",
        )
        self.assertEqual(
            arm_runner._topic_bucket_label({"prog_lang_name": "Pascal", "task_name": "A"}),
            "A (Pascal)",
        )
        self.assertEqual(arm_runner._topic_bucket_label({"task_name": "A"}), "A")
        self.assertEqual(
            arm_runner._topic_bucket_label({"prog_lang_name": "Pascal"}),
            "Задачи без темы (Pascal)",
        )
        self.assertEqual(arm_runner._topic_bucket_label({}), "Задачи без темы")

        topics = arm_runner._topics_used([
            {"topic_id": 1, "topic_name": "A", "verdict": "solved"},
            {"topic_id": 2, "topic_name": "B", "verdict": "failed"},
            {"topic_id": 2, "topic_name": "B", "verdict": "solved"},
        ])
        self.assertEqual(topics[0]["topic_id"], 2)
        self.assertEqual(topics[0]["pairs"], 2)
        self.assertEqual(topics[0]["solved"], 1)
        self.assertEqual(topics[1]["pairs"], 1)

    def test_errors_bucket_key_fallbacks_and_failure_reasons(self):
        from ai.runners import arm_runner

        self.assertEqual(arm_runner._errors_bucket_key({"topic_id": 3}), "t:3")
        self.assertEqual(
            arm_runner._errors_bucket_key({"topic_name": "MyTopic"}), "n:mytopic",
        )
        self.assertEqual(
            arm_runner._errors_bucket_key({"tree_path": "C\\Folder\\Task"}),
            "dl:folder",
        )
        self.assertEqual(
            arm_runner._errors_bucket_key({"task_node_id": 9}), "task:9",
        )
        self.assertEqual(
            arm_runner._errors_bucket_key({"task_name": "T"}), "task:T",
        )
        self.assertEqual(arm_runner._errors_bucket_key({}), "task:?")

        reasons = arm_runner._build_failure_reasons([
            {"failure_reason": "no_code"},
            {"failure_reason": "no_code"},
            {"failure_reason": "unknown_reason"},
            {"failure_reason": ""},
        ])
        self.assertEqual(reasons[0]["key"], "no_code")
        self.assertEqual(reasons[0]["count"], 2)
        self.assertEqual(reasons[0]["percent"], 50.0)
        self.assertEqual(reasons[1]["label"], "unknown_reason")

    def test_prompt_debug_fixed_helpers(self):
        from ai.runners import arm_runner

        fixed_payload = {
            "committed": True,
            "prompt_id": 5,
            "prompt_name": "P",
            "attempts": [
                {"verdict": "failed", "addition": "add"},
                {"verdict": "solved"},
            ],
        }
        row_payload = {
            "model_key": "M", "model_title": "Model", "task_node_id": 1,
            "task_name": "T", "prompt_debug": fixed_payload,
        }
        light_row = {
            "model_key": "M2", "model_title": "Model2", "task_node_id": 1,
            "task_name": "T2", "prompt_debug_state": {"fixed": True, "attempts": 2},
            "prompt_name": "PL",
        }
        self.assertTrue(arm_runner._prompt_debug_row_fixed(row_payload))
        self.assertTrue(arm_runner._prompt_debug_row_fixed(light_row))
        self.assertFalse(arm_runner._prompt_debug_row_fixed({}))
        fixed = arm_runner._prompt_debug_fixed_results([row_payload, light_row, {}])
        self.assertEqual(len(fixed), 2)
        by_topic = arm_runner._prompt_debug_fixed_by_topic([row_payload, light_row])
        self.assertEqual(by_topic[0]["count"], 2)
        self.assertEqual(by_topic[0]["items"][0]["prompt"], "P")
        self.assertEqual(by_topic[0]["items"][1]["prompt"], "PL")
        self.assertEqual(by_topic[0]["items"][1]["attempts"], 2)

        # Лимит items на тему + hidden.
        many = [
            dict(light_row, task_node_id=i, topic_id=1)
            for i in range(arm_runner._REPORT_ERRORS_ITEM_CAP + 2)
        ]
        self.assertEqual(len(many), 8)
        agg = arm_runner._prompt_debug_fixed_by_topic(many)
        self.assertEqual(agg[0]["count"], 8)
        self.assertEqual(agg[0]["hidden"], 2)

    def test_build_batch_report_branches(self):
        from ai.runners import arm_runner

        # Только живые пары без include_live → None.
        live_only = [{"model_key": "M", "verdict": "", "_live": True, "topic_id": 1}]
        self.assertIsNone(arm_runner._build_batch_report(live_only))
        self.assertEqual(
            arm_runner._build_batch_report([], include_live=True), None,
        )
        report = arm_runner._build_batch_report(live_only, include_live=True)
        self.assertEqual(report["running"], 1)
        self.assertEqual(report["total_pairs"], 0)

        rows = [
            {
                "model_key": "M", "model_title": "Model", "verdict": "failed",
                "failure_reason": "dl_unauthorized", "topic_id": 7,
                "topic_name": "Тема7", "task_node_id": 1, "task_name": "T1",
                "tokens": 10, "duration": 1.0, "dl_test_number": 3,
                "dl_error": "send-solution: Не авторизован",
            },
            {
                "model_key": "M", "model_title": "Model", "verdict": "skipped",
                "failure_reason": "skipped", "topic_id": 7,
                "topic_name": "Тема7", "task_node_id": 2, "task_name": "T2",
                "tokens": 5, "duration": 2.0, "truncated": True,
            },
            {
                "model_key": "M", "model_title": "Model", "verdict": "solved",
                "topic_id": None, "tree_path": "C\\Dir\\Task",
                "task_node_id": 3, "task_name": "T3",
                "tokens": 7, "duration": 0.5,
            },
        ]
        report = arm_runner._build_batch_report(
            rows, run_topic_id=7, run_topic_name="RunTopic",
        )
        self.assertEqual(report["solved"], 1)
        self.assertEqual(report["failed"], 1)
        self.assertEqual(report["skipped"], 1)
        self.assertEqual(report["truncated_pairs"], 1)
        self.assertEqual(report["tokens_total"], 22)
        self.assertEqual(report["models_count"], 1)
        self.assertEqual(report["tasks_count"], 3)
        self.assertEqual(report["run_topic"], {"id": 7, "name": "RunTopic"})
        self.assertNotIn("fixed", report["per_model"][0])
        self.assertTrue(report["hints"])
        self.assertIn("Ошибка DL", report["hints"][0])
        errors = report["errors_by_topic"]
        self.assertEqual(errors[0]["count"], 2)
        self.assertEqual(errors[0]["items"][0]["test_number"], 3)
        self.assertEqual(errors[0]["reasons"][0]["key"], "dl_unauthorized")
        self.assertEqual(
            {r["key"] for r in report["failure_reasons"]},
            {"dl_unauthorized", "skipped"},
        )

        # Один бакет с fixed-парой (обход известного бага _per_bucket с key).
        fixed_rows = [{
            "model_key": "M", "model_title": "Model", "verdict": "solved",
            "topic_id": 1, "topic_name": "T", "task_node_id": 1,
            "prompt_debug": {
                "committed": True, "prompt_id": 1, "prompt_name": "P",
                "attempts": [{"verdict": "failed"}, {"verdict": "solved"}],
            },
        }]
        fixed_report = arm_runner._build_batch_report(fixed_rows)
        self.assertEqual(fixed_report["per_model"][0]["fixed"], 1)
        self.assertEqual(fixed_report["per_topic"][0]["fixed"], 1)

    def test_attach_helpers_and_interim_reports(self):
        from ai.runners import arm_runner

        self.assertIsNone(arm_runner._attach_log_lines(None, ["x"]))
        report = {"a": 1}
        self.assertIs(arm_runner._attach_log_lines(report, ["x"]), report)
        self.assertEqual(report["log_lines"], ["x"])
        arm_runner._attach_log_lines(report, None)
        self.assertEqual(report["log_lines"], [])

        self.assertIsNone(arm_runner._attach_run_meta(None, 10, 20))
        meta_report = {}
        arm_runner._attach_run_meta(meta_report, 10, 20)
        self.assertEqual(meta_report["run_meta"]["duration_seconds"], 10.0)
        self.assertFalse(meta_report["run_meta"]["running"])
        arm_runner._attach_run_meta(meta_report, 10, None, now_ts=25)
        self.assertEqual(meta_report["run_meta"]["duration_seconds"], 15.0)
        self.assertTrue(meta_report["run_meta"]["running"])
        arm_runner._attach_run_meta(meta_report, None, None, now_ts=25)
        self.assertIsNone(meta_report["run_meta"]["duration_seconds"])
        arm_runner._attach_run_meta(meta_report, 10, None, now_ts=None)
        self.assertIsNone(meta_report["run_meta"]["duration_seconds"])

        empty = arm_runner._empty_interim_report()
        self.assertEqual(empty["total_pairs"], 0)
        self.assertEqual(empty["per_model"], [])

        single_job = _make_job("s", run_type=AIModelTestRun.RUN_TYPE_SINGLE)
        self.assertIsNone(arm_runner._interim_live_report(single_job))

        batch_job = _make_job("b", results=[], log_lines=[{"text": "log"}])
        interim = arm_runner._interim_live_report(batch_job)
        self.assertTrue(interim["interim"])
        self.assertEqual(interim["log_lines"], [{"text": "log"}])
        self.assertIn("run_meta", interim)

        pd_job = _make_job(
            "p", run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
            prompt_attempts=2, results=[{
                "model_key": "M", "model_title": "M", "verdict": "solved",
                "topic_id": 1, "task_node_id": 1,
                "prompt_debug": {
                    "committed": True, "prompt_id": 3, "prompt_name": "P",
                    "attempts": [{"verdict": "solved"}], "verification": {"verdict": "solved"},
                },
            }],
        )
        pd_interim = arm_runner._interim_live_report(pd_job)
        self.assertIn("prompt_debug", pd_interim)
        self.assertEqual(pd_interim["prompt_debug"]["committed_pairs"], 1)


class ArmSolveMessageDbExtraTests(_ArmFixtureMixin, TestCase):
    def setUp(self):
        self._make_fixture()

    def test_build_solve_message_with_prompt_id_and_bad_id(self):
        from ai.runners import arm_runner

        msg = arm_runner._build_solve_message(
            "условие", "Pascal", "Тема", "Русский", prompt_id=self.prompt.pk,
        )
        self.assertIn("PROMPT: условие", msg)
        bad = arm_runner._build_solve_message(
            "условие", "Pascal", "Тема", "Русский", prompt_id="not-a-number",
        )
        self.assertIn("Solve the programming problem", bad)
        missing = arm_runner._build_solve_message(
            "условие", "Pascal", "Тема", "Русский", prompt_id=99999999,
        )
        self.assertIn("Solve the programming problem", missing)

    def test_resolve_batch_prompt_binding_and_cache(self):
        from ai.models import ArmPromptBinding
        from ai.runners import arm_runner

        cache = {}
        self.assertIsNone(
            arm_runner._resolve_batch_prompt(self.task, self.lang.pk, cache),
        )
        ArmPromptBinding.objects.create(
            programming_language=self.lang, topic=self.topic,
            mode=ArmPromptBinding.MODE_SOLVE, prompt=self.prompt,
        )
        cache.clear()
        self.assertEqual(
            arm_runner._resolve_batch_prompt(self.task, self.lang.pk, cache),
            self.prompt.pk,
        )
        cache_key = (self.lang.pk, self.topic.pk)
        self.assertEqual(cache[cache_key], self.prompt.pk)

        # Привязка указывает на промпт другого режима → None.
        other = Prompt.objects.create(
            prompt_name_ru="FindErr", prompt_text_ru="FE",
            mode=Prompt.MODE_FIND_ERROR, owner=self.user,
            programming_language=self.lang, topic=self.topic,
        )
        ArmPromptBinding.objects.filter(
            programming_language=self.lang, topic=self.topic,
            mode=ArmPromptBinding.MODE_SOLVE,
        ).update(prompt=other)
        cache.clear()
        self.assertIsNone(
            arm_runner._resolve_batch_prompt(self.task, self.lang.pk, cache),
        )
        # fallback_language_id пустой → язык задачи.
        cache.clear()
        self.assertIsNone(
            arm_runner._resolve_batch_prompt(self.task, None, cache),
        )


class ArmRunControlExtraTests(_ArmFixtureMixin, TestCase):
    def setUp(self):
        self._make_fixture()
        self._saved_jobs = None

    def _patch_jobs(self, data):
        from ai.runners import arm_runner

        return patch.object(arm_runner, "_jobs", data)

    def test_update_job_missing_and_db_error_swallowed(self):
        from ai.runners import arm_runner

        arm_runner._update_job("definitely-missing", status="failed")

        run_id = uuid.uuid4().hex
        job = _make_job(run_id, completed_pairs=2, total_pairs=4,
                        current_task_name="T", current_model_key="M")
        with self._patch_jobs({run_id: job}):
            with patch.object(arm_runner.AIModelTestRun.objects, "filter") as filt:
                filt.return_value.update.side_effect = RuntimeError("db down")
                arm_runner._update_job(run_id, completed_pairs=3)
        self.assertEqual(job["completed_pairs"], 3)
        self.assertTrue(filt.called)

    def test_cancel_arm_run_empty_missing_orphan_and_live_job(self):
        from ai.runners import arm_runner

        self.assertFalse(arm_runner.cancel_arm_run(""))
        self.assertFalse(arm_runner.cancel_arm_run("no-such-run"))

        orphan = self._make_run(status=AIModelTestRun.STATUS_RUNNING)
        # Осиротевший DB-прогон без in-memory job тоже считается найденным
        # (статус переведён в cancelled → True).
        self.assertTrue(arm_runner.cancel_arm_run(orphan.run_id))
        orphan.refresh_from_db()
        self.assertEqual(orphan.status, AIModelTestRun.STATUS_CANCELLED)
        self.assertEqual(orphan.error_message, "Прервано пользователем")
        self.assertIsNotNone(orphan.finished_at)

        paused = self._make_run(status=AIModelTestRun.STATUS_PAUSED)
        self.assertTrue(arm_runner.cancel_arm_run(paused.run_id))
        paused.refresh_from_db()
        self.assertEqual(paused.status, AIModelTestRun.STATUS_CANCELLED)

        live_run = self._make_run(status=AIModelTestRun.STATUS_RUNNING)
        live_job = _make_job(live_run.run_id)
        with self._patch_jobs({live_run.run_id: live_job}):
            self.assertTrue(arm_runner.cancel_arm_run(live_run.run_id))
        self.assertTrue(live_job["cancel_requested"])
        self.assertTrue(live_job["cancelled"])
        self.assertEqual(live_job["status"], "cancelled")
        live_run.refresh_from_db()
        self.assertEqual(live_run.status, AIModelTestRun.STATUS_CANCELLED)

    def test_pause_and_resume_live_job(self):
        from ai.runners import arm_runner

        run = self._make_run(status=AIModelTestRun.STATUS_RUNNING)
        job = _make_job(run.run_id)
        with self._patch_jobs({run.run_id: job}):
            self.assertTrue(arm_runner.pause_arm_run(run.run_id))
        self.assertTrue(job["pause_requested"])
        self.assertTrue(job["paused"])
        self.assertEqual(job["status"], "paused")
        run.refresh_from_db()
        self.assertEqual(run.status, AIModelTestRun.STATUS_PAUSED)

        with self._patch_jobs({run.run_id: job}):
            self.assertTrue(arm_runner.resume_arm_run(run.run_id))
        self.assertFalse(job["pause_requested"])
        self.assertEqual(job["status"], "running")
        run.refresh_from_db()
        self.assertEqual(run.status, AIModelTestRun.STATUS_RUNNING)

    def test_pause_and_resume_worker_db_and_non_worker(self):
        from ai.runners import arm_runner

        worker_run = self._make_run(
            status=AIModelTestRun.STATUS_RUNNING,
            executor=AIModelTestRun.EXECUTOR_WORKER,
        )
        with self._patch_jobs({}):
            self.assertTrue(arm_runner.pause_arm_run(worker_run.run_id))
            worker_run.refresh_from_db()
            self.assertEqual(worker_run.status, AIModelTestRun.STATUS_PAUSED)
            # Повторная пауза уже не running → False.
            self.assertFalse(arm_runner.pause_arm_run(worker_run.run_id))
            self.assertTrue(arm_runner.resume_arm_run(worker_run.run_id))
            worker_run.refresh_from_db()
            self.assertEqual(worker_run.status, AIModelTestRun.STATUS_RUNNING)
            self.assertFalse(arm_runner.resume_arm_run(worker_run.run_id))

        inline_run = self._make_run(
            status=AIModelTestRun.STATUS_RUNNING,
            executor=AIModelTestRun.EXECUTOR_INLINE,
        )
        with self._patch_jobs({}):
            self.assertFalse(arm_runner.pause_arm_run(inline_run.run_id))
            self.assertFalse(arm_runner.resume_arm_run(inline_run.run_id))
            self.assertFalse(arm_runner.pause_arm_run("missing"))
            self.assertFalse(arm_runner.resume_arm_run("missing"))

    def test_status_helpers_local_and_db(self):
        from ai.runners import arm_runner

        self.assertEqual(arm_runner._db_run_status(""), "")
        self.assertEqual(arm_runner._db_run_status("missing"), "")

        run = self._make_run(status=AIModelTestRun.STATUS_PAUSED)
        self.assertEqual(arm_runner._db_run_status(run.run_id), "paused")
        with self._patch_jobs({}):
            self.assertTrue(arm_runner._is_pause_requested(run.run_id))
            self.assertFalse(arm_runner._is_cancel_requested(run.run_id))

        job = _make_job(run.run_id, pause_requested=True, cancel_requested=True)
        with self._patch_jobs({run.run_id: job}):
            self.assertTrue(arm_runner._is_pause_requested(run.run_id))
            self.assertTrue(arm_runner._is_cancel_requested(run.run_id))

        AIModelTestRun.objects.filter(pk=run.pk).update(
            status=AIModelTestRun.STATUS_CANCELLED,
        )
        with self._patch_jobs({}):
            self.assertFalse(arm_runner._is_pause_requested(run.run_id))
            self.assertTrue(arm_runner._is_cancel_requested(run.run_id))

    def test_wait_resume_returns_false_when_cancelled_on_pause(self):
        from ai.runners import arm_runner

        run = self._make_run(status=AIModelTestRun.STATUS_PAUSED)
        calls = {"pause": 0}

        def pause_side(rid):
            calls["pause"] += 1
            return calls["pause"] == 1

        with patch.object(arm_runner, "_is_pause_requested", side_effect=pause_side):
            with patch.object(arm_runner, "_is_cancel_requested", return_value=True):
                with patch.object(arm_runner.time, "sleep"):
                    self.assertFalse(arm_runner._wait_resume(run.run_id))

    def test_save_batch_task_solution_invalid_prompt_and_cache(self):
        from ai.runners import arm_runner

        with patch(
            "ai.services.solution_cache.record_batch_solution",
            return_value="saved",
        ) as rec:
            self.assertTrue(arm_runner._save_batch_task_solution(
                task=self.task, model={"key": "M", "title": "Model"},
                code="code", dl_comment="ok", file_extension=".pas",
                topic_name="T", task_prompt_id="bad-int",
                prompt_name_cache={}, course_id=None, session_id="sid",
                created_by=self.user, external_user_id="ext",
                programming_language_id=self.lang.pk, test_log=None,
            ))
        self.assertIsNone(rec.call_args.kwargs["prompt_id"])
        self.assertEqual(rec.call_args.kwargs["prompt_name"], "")

        cache = {}
        with patch(
            "ai.services.solution_cache.record_batch_solution",
            return_value="already_solved",
        ) as rec2:
            self.assertFalse(arm_runner._save_batch_task_solution(
                task=self.task, model={"key": "M", "title": "Model"},
                code="code", dl_comment="ok", file_extension=".pas",
                topic_name="T", task_prompt_id=self.prompt.pk,
                prompt_name_cache=cache, course_id=None, session_id="sid",
                created_by=self.user, external_user_id="ext",
                programming_language_id=self.lang.pk, test_log=None,
            ))
        self.assertEqual(cache[self.prompt.pk], "ПромптExtra")
        self.assertEqual(rec2.call_args.kwargs["prompt_name"], "ПромптExtra")

    def test_resolve_user_variants(self):
        from ai.runners import arm_runner

        user, username, ext_id, full = arm_runner._resolve_user(self.user.pk)
        self.assertEqual(user, self.user)
        self.assertEqual(username, self.user.username)
        self.assertEqual(ext_id, self.user.username)
        self.assertEqual(full, self.user.username)

        ExternalDLAccount.objects.create(
            user=self.user, external_user_id="dl-42", external_login="dl-login",
        )
        user, _, ext_id, _ = arm_runner._resolve_user(self.user.pk)
        self.assertEqual(ext_id, "dl-42")

        user, username, ext_id, full = arm_runner._resolve_user(99999999)
        self.assertIsNone(user)
        self.assertEqual(username, "")
        self.assertEqual(ext_id, "")
        self.assertEqual(full, "")

    def test_prompt_display_name(self):
        from ai.runners import arm_runner

        self.assertEqual(arm_runner._prompt_display_name(self.prompt.pk), "ПромптExtra")
        self.assertEqual(arm_runner._prompt_display_name(99999999), "")


class ArmSingleRunWorkerExtraTests(_ArmFixtureMixin, TestCase):
    def setUp(self):
        self._make_fixture()

    def test_run_job_worker_no_models(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        job = _make_job(run_id, run_type=AIModelTestRun.RUN_TYPE_SINGLE)
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(arm_runner, "get_runtime_model_handlers", return_value={}):
                arm_runner._run_job_worker(
                    run_id, "вопрос", ["Absent"], self.user.pk,
                )
        self.assertEqual(job["status"], "failed")
        self.assertIn("модели недоступны", job["error_message"])
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_FAILED)
        log = AIRequestLog.objects.get(message="вопрос")
        self.assertEqual(log.status, AIRequestLog.STATUS_ERROR)
        self.assertEqual(log.error_message, "Выбранные модели недоступны")

    def test_run_job_worker_success_error_empty_and_truncated(self):
        from ai.runners import arm_runner

        async def ok_handler(message, client_id):
            return ("Ответ модели", "12", False, False, "34")

        async def error_handler(message, client_id):
            return ("Ошибка неизвестная", 0, True, False)

        async def empty_handler(message, client_id):
            return ("", 0)

        async def boom_handler(message, client_id):
            raise RuntimeError("provider down")

        handlers = {
            "M_ok": {"title": "Ok", "handler": ok_handler},
            "M_err": {"title": "Err", "handler": error_handler},
            "M_empty": {"title": "Empty", "handler": empty_handler},
            "M_boom": {"title": "Boom", "handler": boom_handler},
        }
        run_id = uuid.uuid4().hex
        job = _make_job(run_id, run_type=AIModelTestRun.RUN_TYPE_SINGLE)
        keys = list(handlers)
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(arm_runner, "get_runtime_model_handlers", return_value=handlers):
                arm_runner._run_job_worker(
                    run_id, "вопрос", keys, self.user.pk,
                )
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["completed_models"], 4)
        self.assertEqual(len(job["results"]), 4)
        by_key = {r["model_key"]: r for r in job["results"]}
        self.assertEqual(by_key["M_ok"]["status"], "ok")
        self.assertFalse(by_key["M_ok"]["truncated"])
        self.assertEqual(by_key["M_ok"]["tokens"], 12)
        self.assertEqual(by_key["M_ok"]["tokens_prompt"], 34)
        self.assertEqual(by_key["M_err"]["status"], "error")
        self.assertIn("пустой ответ", by_key["M_empty"]["short_response"])
        self.assertEqual(by_key["M_boom"]["status"], "error")
        self.assertIn("provider down", by_key["M_boom"]["short_response"])

        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_COMPLETED)
        self.assertEqual(AIModelTestResult.objects.filter(run=run).count(), 4)
        log = AIRequestLog.objects.get(message="вопрос")
        self.assertEqual(log.status, AIRequestLog.STATUS_SUCCESS)
        self.assertEqual(log.tokens, 12)
        self.assertEqual(log.tokens_prompt, 34)

    def test_run_job_worker_truncated_by_cut_flag(self):
        from ai.runners import arm_runner

        async def cut_handler(message, client_id):
            return ("обрезано", 0, False, True)

        handlers = {"M_cut": {"title": "Cut", "handler": cut_handler}}
        run_id = uuid.uuid4().hex
        job = _make_job(run_id, run_type=AIModelTestRun.RUN_TYPE_SINGLE)
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(arm_runner, "get_runtime_model_handlers", return_value=handlers):
                arm_runner._run_job_worker(
                    run_id, "вопрос", ["M_cut"], self.user.pk,
                )
        self.assertTrue(job["results"][0]["truncated"])

    def test_run_job_worker_evicted_mid_run(self):
        from ai.runners import arm_runner

        async def handler(message, client_id):
            return ("Ответ", 1)

        class _EvictingJobs(dict):
            def __init__(self, data, fail_on_call):
                super().__init__(data)
                self.calls = 0
                self.fail_on_call = fail_on_call

            def get(self, key, default=None):
                self.calls += 1
                if self.calls >= self.fail_on_call:
                    return None
                return super().get(key, default)

        handlers = {"M": {"title": "Model", "handler": handler}}
        run_id = uuid.uuid4().hex
        jobs = _EvictingJobs({run_id: _make_job(
            run_id, run_type=AIModelTestRun.RUN_TYPE_SINGLE,
        )}, fail_on_call=2)
        with patch.object(arm_runner, "_jobs", jobs):
            with patch.object(arm_runner, "get_runtime_model_handlers", return_value=handlers):
                arm_runner._run_job_worker(run_id, "вопрос", ["M"], self.user.pk)
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_FAILED)
        self.assertIn("evicted", run.error_message)
        log = AIRequestLog.objects.get(message="вопрос")
        self.assertEqual(log.error_message, "ARM job evicted while running")

    def test_run_job_worker_evicted_after_last_model_rebuilds_completed(self):
        from ai.runners import arm_runner

        async def handler(message, client_id):
            return ("Ответ", 3)

        class _EvictingJobs(dict):
            def __init__(self, data, fail_on_call):
                super().__init__(data)
                self.calls = 0
                self.fail_on_call = fail_on_call

            def get(self, key, default=None):
                self.calls += 1
                if self.calls >= self.fail_on_call:
                    return None
                return super().get(key, default)

        handlers = {"M": {"title": "Model", "handler": handler}}
        run_id = uuid.uuid4().hex
        # Вызовы get: №1 — _update_job(total), №2 — после модели (не evict),
        # №3 — финальный блок → evict после последней модели.
        jobs = _EvictingJobs({run_id: _make_job(
            run_id, run_type=AIModelTestRun.RUN_TYPE_SINGLE,
        )}, fail_on_call=3)
        with patch.object(arm_runner, "_jobs", jobs):
            with patch.object(arm_runner, "get_runtime_model_handlers", return_value=handlers):
                arm_runner._run_job_worker(run_id, "вопрос", ["M"], self.user.pk)
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_COMPLETED)
        self.assertIn("summary", run.report)
        log = AIRequestLog.objects.get(message="вопрос")
        self.assertEqual(log.status, AIRequestLog.STATUS_SUCCESS)

    def test_run_job_worker_outer_exception_marks_failed(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        job = _make_job(run_id, run_type=AIModelTestRun.RUN_TYPE_SINGLE)
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(
                arm_runner, "get_runtime_model_handlers",
                side_effect=RuntimeError("handlers exploded"),
            ):
                arm_runner._run_job_worker(run_id, "вопрос", ["M"], self.user.pk)
        self.assertEqual(job["status"], "failed")
        self.assertIn("handlers exploded", job["error_message"])

    def test_start_arm_sequential_run_validation_and_thread(self):
        from ai.runners import arm_runner

        async def handler(message, client_id):
            return ("ok", 1)

        handlers = {"M": {"title": "Model", "handler": handler}}
        with patch.object(arm_runner, "get_runtime_model_handlers", return_value=handlers):
            rid, err = arm_runner.start_arm_sequential_run("msg", ["Absent"], self.user.pk)
        self.assertIsNone(rid)
        self.assertIn("доступную модель", err)

        created = {}

        class _FakeThread:
            def __init__(self, target=None, args=(), kwargs=None, **kw):
                created.update(
                    target=target, args=args, kwargs=kwargs or {}, extra=kw,
                )

            def start(self):
                created["started"] = True

        with patch.object(arm_runner, "get_runtime_model_handlers", return_value=handlers):
            with patch.object(arm_runner.threading, "Thread", _FakeThread):
                rid, err = arm_runner.start_arm_sequential_run(
                    "msg", ["M"], self.user.pk, prompt_id=self.prompt.pk,
                    run_params={"model_keys": ["M"]},
                )
        self.assertEqual(err, "")
        self.assertTrue(created["started"])
        self.assertEqual(created["target"], arm_runner._run_job_worker)
        self.assertEqual(created["extra"]["name"], f"arm-sequential-run-{rid[:8]}")
        try:
            self.assertIn(rid, arm_runner._jobs)
            self.assertEqual(arm_runner._jobs[rid]["current_model_key"], "M")
        finally:
            arm_runner._jobs.pop(rid, None)


class ArmCarvingAndDlExtraTests(SimpleTestCase):
    """Карвинг кода и _test_solution_on_dl: ветки фолбэков и ошибок."""

    def test_clean_model_text_and_prose_gate(self):
        from ai.runners import arm_runner

        self.assertEqual(arm_runner._clean_model_text("<b>hi</b>"), "hi")
        self.assertEqual(arm_runner._clean_model_text("  "), "")
        asm = "mov ax, 1\nmov ax, 1\n"
        self.assertTrue(arm_runner._clean_model_text(asm, ".i86").startswith("mov"))

    def test_carve_code_block_returns_empty_without_two_code_lines(self):
        from ai.runners import arm_runner

        self.assertEqual(arm_runner._carve_code_block("просто текст"), "")
        self.assertEqual(
            arm_runner._carve_code_block("int x = 1;\nпросто текст"),
            "",
        )

    def test_carve_code_block_with_comment_spans_and_prose(self):
        from ai.runners import arm_runner

        text = (
            "Вот решение:\n"
            "/* header */\n"
            "int main() {\n"
            "  return 0;\n"
            "}\n"
            "Готово."
        )
        carved = arm_runner._carve_code_block(text, ".c")
        self.assertIn("int main", carved)

        with patch.object(arm_runner, "_looks_like_prose", return_value=True):
            self.assertEqual(arm_runner._carve_code_block(text, ".c"), "")

    def test_accept_fence_branches(self):
        from ai.runners import arm_runner
        from ai.services import code_carver

        text = "Вот код:\n```c\nint main() { return 0; }\n```\n"
        # Прозаический блок отвергается.
        with patch.object(arm_runner, "_looks_like_prose", return_value=True):
            self.assertEqual(arm_runner._extract_code_pipeline(text, ".c"), "")
        # sanitize вернул пусто → фолбэк-тиры тоже пусты.
        with patch.object(code_carver, "sanitize_fenced_block", return_value=""):
            with patch.object(arm_runner, "_looks_like_code", return_value=False):
                with patch.object(arm_runner, "_mid_prose_lines", return_value=["x"]):
                    self.assertEqual(arm_runner._extract_code_pipeline(text, ".c"), "")
        # Структурник отверг кандидата → идём в фолбэки.
        with patch.object(
            arm_runner, "_looks_like_code", return_value=False,
        ):
            with patch.object(arm_runner, "_looks_like_prose", return_value=False):
                with patch.object(arm_runner, "_mid_prose_lines", return_value=["x"]):
                    self.assertEqual(arm_runner._extract_code_pipeline(text, ".c"), "")
        # _mid_prose_lines отвергает без структурника.
        with patch.object(arm_runner, "_looks_like_prose", return_value=False):
            with patch.object(arm_runner, "_mid_prose_lines", return_value=["x"]):
                with patch.object(arm_runner, "_looks_like_code", return_value=True):
                    self.assertEqual(arm_runner._extract_code_pipeline(text, ".c"), "")

    def test_unclosed_fence_after_closed_block_returns_tail_or_empty(self):
        from ai.runners import arm_runner

        text = (
            "черновик:\n```c\nint draft = 0;\n```\n"
            "финал:\n```c\nint main() { return 1; }\n"
        )
        code = arm_runner._extract_code_pipeline(text, ".c")
        self.assertIn("int main", code)
        self.assertNotIn("draft", code)

        with patch.object(arm_runner, "_looks_like_prose", return_value=True):
            self.assertEqual(arm_runner._extract_code_pipeline(text, ".c"), "")

    def test_unclosed_fence_without_closed_block(self):
        from ai.runners import arm_runner

        text = "Решение:\n```c\nint main() { return 0; }\n"
        code = arm_runner._extract_code_pipeline(text, ".c")
        self.assertIn("int main", code)

        with patch.object(arm_runner, "_looks_like_prose", return_value=True):
            with patch.object(arm_runner, "_looks_like_code", return_value=False):
                self.assertEqual(arm_runner._extract_code_pipeline(text, ".c"), "")

    def test_relaxed_structural_tier_for_no_fence_cot(self):
        from ai.runners import arm_runner
        from ai.services import code_carver

        text = "рассуждение " * 20 + "int main() { return 0; }"
        calls = {}

        def fake_structural(src, relaxed=False):
            calls["relaxed"] = relaxed
            return "int main() { return 0; }" if relaxed else ""

        with patch.object(code_carver, "extract_mpa_c", fake_structural):
            with patch.object(arm_runner, "_looks_like_prose", return_value=False):
                with patch.object(arm_runner, "_looks_like_code", return_value=False):
                    with patch.object(arm_runner, "_mid_prose_lines", return_value=[]):
                        code = arm_runner._extract_code_pipeline(text, ".mpc")
        self.assertEqual(code, "int main() { return 0; }")
        self.assertTrue(calls["relaxed"])

    def test_no_ext_structural_selection_by_markers(self):
        from ai.runners import arm_runner
        from ai.services import code_carver

        with patch.object(code_carver, "has_asm_markers", return_value=True):
            with patch.object(
                code_carver, "extract_asm_i86",
                return_value="mov ax, 1\nint 20h",
            ) as asm:
                code = arm_runner._extract_code_pipeline("mov ax, 1", "")
        self.assertEqual(code, "mov ax, 1\nint 20h")
        self.assertTrue(asm.called)

        with patch.object(code_carver, "has_asm_markers", return_value=False):
            with patch.object(code_carver, "has_mpa_markers", return_value=True):
                with patch.object(
                    code_carver, "extract_mpa_c",
                    return_value="int main() { return 0; }",
                ):
                    code = arm_runner._extract_code_pipeline("int main", "")
        self.assertIn("main", code)

    def test_extract_code_from_response_alt_cut_rescue_and_marker_gate(self):
        from ai.runners import arm_runner

        with patch.object(
            arm_runner, "_extract_code_pipeline",
            side_effect=["", "int main() { return 0; }"],
        ) as pipe:
            with patch(
                "ai.services.code_carver.has_language_marker", return_value=True,
            ):
                code = arm_runner._extract_code_from_response("raw", ".c")
        self.assertIn("main", code)
        self.assertEqual(pipe.call_count, 2)
        self.assertFalse(pipe.call_args_list[1].kwargs["apply_alt_cut"])

        with patch.object(
            arm_runner, "_extract_code_pipeline", return_value="junk",
        ):
            with patch(
                "ai.services.code_carver.has_language_marker", return_value=False,
            ):
                self.assertEqual(
                    arm_runner._extract_code_from_response("raw", ".mpc"), "",
                )
        self.assertEqual(arm_runner._extract_code_from_response("", ".c"), "")

    def test_test_solution_on_dl_course_and_unauthorized_submit(self):
        from ai.integrations.dl_api_client import DLUnauthorizedError
        from ai.runners import arm_runner

        with patch(
            "ai.integrations.dl_api_client.ensure_course_session",
        ) as ensure:
            with patch(
                "ai.integrations.dl_api_client.send_solution_to_dl",
                side_effect=DLUnauthorizedError("Не авторизован"),
            ):
                result = arm_runner._test_solution_on_dl(
                    "sid", 10, "code", ".pas", course_id=20,
                )
        ensure.assert_called_once_with("sid", 20, 10)
        self.assertTrue(result["unauthorized"])
        self.assertIn("Не авторизован", result["submit_error"])
        self.assertEqual(result["verdict"], None)

    def test_test_solution_on_dl_server_error_taskid_fallback_accepted(self):
        from ai.integrations.dl_api_client import DLServerError
        from ai.runners import arm_runner

        calls = []

        def send(session_id, node_id, code, ext, **kw):
            calls.append(node_id)
            if len(calls) == 1:
                raise DLServerError("bad node")
            return {"queueId": 55}

        poll = {"isFinished": True, "comment": "Все тесты успешно пройдены",
                "deltaId": "7", "deltaName": "Delta-7"}
        with patch("ai.integrations.dl_api_client.send_solution_to_dl", side_effect=send):
            with patch(
                "ai.integrations.dl_api_client.get_solution_result_from_dl",
                return_value=poll,
            ):
                with patch.object(arm_runner.time, "sleep"):
                    result = arm_runner._test_solution_on_dl(
                        "sid", 10, "code", ".pas", task_id=99, max_polls=1,
                    )
        self.assertEqual(calls, [10, 99])
        self.assertEqual(result["verdict"], "solved")
        self.assertEqual(result["submit_error"], "")
        self.assertEqual(result["delta_id"], 7)
        self.assertEqual(result["delta_name"], "Delta-7")

    def test_test_solution_on_dl_server_error_taskid_fallback_rejected_and_exception(self):
        from ai.integrations.dl_api_client import DLServerError
        from ai.runners import arm_runner

        def send_rejected(session_id, node_id, code, ext, **kw):
            if node_id == 10:
                raise DLServerError("bad")
            return {"queueId": 0, "message": "still bad"}

        with patch("ai.integrations.dl_api_client.send_solution_to_dl", side_effect=send_rejected):
            result = arm_runner._test_solution_on_dl(
                "sid", 10, "code", ".pas", task_id=99,
            )
        self.assertIn("проба taskId=99", result["submit_error"])
        self.assertIn("still bad", result["submit_error"])
        self.assertIn("DL отклонил отправку", result["submit_error"])
        self.assertIsNone(result["verdict"])

        def send_raises(session_id, node_id, code, ext, **kw):
            if node_id == 10:
                raise DLServerError("bad")
            raise RuntimeError("alt boom")

        with patch("ai.integrations.dl_api_client.send_solution_to_dl", side_effect=send_raises):
            result = arm_runner._test_solution_on_dl(
                "sid", 10, "code", ".pas", task_id=99,
            )
        self.assertIn("проба taskId=99", result["submit_error"])
        self.assertIn("alt boom", result["submit_error"])

    def test_test_solution_on_dl_generic_exception_and_bad_queue_id(self):
        from ai.runners import arm_runner

        with patch(
            "ai.integrations.dl_api_client.send_solution_to_dl",
            side_effect=RuntimeError("network"),
        ):
            result = arm_runner._test_solution_on_dl("sid", 1, "c", ".pas")
        self.assertIn("network", result["submit_error"])
        self.assertEqual(result["queue_id"], 0)

        with patch(
            "ai.integrations.dl_api_client.send_solution_to_dl",
            return_value={"queueId": 0, "message": "rejected"},
        ):
            result = arm_runner._test_solution_on_dl("sid", 1, "c", ".pas")
        self.assertIn("queueId=0", result["submit_error"])
        self.assertIn("rejected", result["submit_error"])

        with patch(
            "ai.integrations.dl_api_client.send_solution_to_dl",
            return_value={"queueId": -1},
        ):
            result = arm_runner._test_solution_on_dl("sid", 1, "c", ".pas")
        self.assertIn("queueId=-1", result["submit_error"])

    def test_test_solution_on_dl_cancel_run_id_and_cancel_check(self):
        from ai.runners import arm_runner

        with patch(
            "ai.integrations.dl_api_client.send_solution_to_dl",
            return_value={"queueId": 5},
        ):
            with patch.object(arm_runner, "_is_cancel_requested", return_value=True):
                result = arm_runner._test_solution_on_dl(
                    "sid", 1, "c", ".pas", run_id="run-cancel",
                )
        self.assertTrue(result["cancelled"])
        self.assertEqual(result["submit_error"], "cancelled")

        with patch(
            "ai.integrations.dl_api_client.send_solution_to_dl",
            return_value={"queueId": 5},
        ):
            result = arm_runner._test_solution_on_dl(
                "sid", 1, "c", ".pas", cancel_check=lambda: True,
            )
        self.assertTrue(result["cancelled"])

    def test_test_solution_on_dl_poll_unauthorized_exception_and_bad_delta(self):
        from ai.integrations.dl_api_client import DLUnauthorizedError
        from ai.runners import arm_runner

        with patch(
            "ai.integrations.dl_api_client.send_solution_to_dl",
            return_value={"queueId": 5},
        ):
            with patch(
                "ai.integrations.dl_api_client.get_solution_result_from_dl",
                side_effect=DLUnauthorizedError("expired"),
            ):
                with patch.object(arm_runner.time, "sleep"):
                    result = arm_runner._test_solution_on_dl("sid", 1, "c", ".pas")
        self.assertTrue(result["unauthorized"])
        self.assertIn("get-solution-result", result["submit_error"])

        with patch(
            "ai.integrations.dl_api_client.send_solution_to_dl",
            return_value={"queueId": 5},
        ):
            with patch(
                "ai.integrations.dl_api_client.get_solution_result_from_dl",
                side_effect=RuntimeError("poll boom"),
            ):
                with patch.object(arm_runner.time, "sleep"):
                    result = arm_runner._test_solution_on_dl("sid", 1, "c", ".pas")
        self.assertIn("poll boom", result["submit_error"])

        with patch(
            "ai.integrations.dl_api_client.send_solution_to_dl",
            return_value={"queueId": 5},
        ):
            with patch(
                "ai.integrations.dl_api_client.get_solution_result_from_dl",
                return_value={
                    "isFinished": True, "comment": "Wrong answer",
                    "deltaId": "not-int", "deltaName": "",
                },
            ):
                with patch.object(arm_runner.time, "sleep"):
                    result = arm_runner._test_solution_on_dl(
                        "sid", 1, "c", ".pas", max_polls=1,
                    )
        self.assertEqual(result["delta_id"], 0)
        self.assertEqual(result["verdict"], "failed")
        self.assertEqual(result["comment"], "Wrong answer")

    def test_test_solution_on_dl_timeout(self):
        from ai.runners import arm_runner

        with patch(
            "ai.integrations.dl_api_client.send_solution_to_dl",
            return_value={"queueId": 5},
        ):
            with patch(
                "ai.integrations.dl_api_client.get_solution_result_from_dl",
                return_value={"isFinished": False},
            ):
                with patch.object(arm_runner.time, "sleep"):
                    result = arm_runner._test_solution_on_dl(
                        "sid", 1, "c", ".pas", max_polls=2, poll_interval=1.5,
                    )
        self.assertIn("timeout", result["submit_error"])
        self.assertIn("3.0", result["submit_error"])
        self.assertIsNone(result["verdict"])


class _BatchFixtureMixin(_ArmFixtureMixin):
    def _batch_ctx(self, run=None, task_ctxs=None, **overrides):
        run = run or self._make_run()
        log = AIRequestLog.objects.create(
            user=self.user,
            source=AIRequestLog.SOURCE_ARM,
            mode=AIRequestLog.MODE_BATCH_SOLVE,
            message=f"Batch solve run {run.run_id}",
            sent_at=timezone.now(),
        )
        task_ctx = {
            "task": self.task,
            "node_id": self.task.node_id,
            "task_name": self.task.name,
            "effective_ext": ".pas",
            "prog_lang_name": "Pascal",
            "topic_name": "Тема",
            "topic_id": self.topic.pk,
            "prompt_id": None,
            "tree_path": "",
            "solve_message": "Реши задачу",
        }
        ctx = {
            "run_id": run.run_id,
            "session_id": "DLSID-1",
            "user_id": self.user.pk,
            "user": self.user,
            "external_id": "ext",
            "course_id": None,
            "ui_language": "Русский",
            "dl_test": True,
            "save_solutions": False,
            "use_solution_examples": True,
            "delta": "",
            "file_name": "",
            "programming_language_id": self.lang.pk,
            "test_run": run,
            "log": log,
            "task_ctxs": task_ctxs if task_ctxs is not None else [task_ctx],
            "execution_ctxs": task_ctxs if task_ctxs is not None else [task_ctx],
            "prompt_name_cache": {},
            "rerun_pairs": None,
            "start_time": run.started_at,
            "run_type": AIModelTestRun.RUN_TYPE_BATCH,
            "prompt_attempts": 0,
            "prompt_debug_payloads": {},
            "prompt_debug_skipped": set(),
        }
        ctx.update(overrides)
        return ctx

    def _model(self, handler=None, key="M", title="Model"):
        return {"key": key, "title": title, "handler": handler}


class ArmBatchPrepareExtraTests(_BatchFixtureMixin, TestCase):
    def setUp(self):
        self._make_fixture()

    def test_prepare_no_tasks_marks_failed(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        job = _make_job(run_id)
        state = {}
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch("ai.services.task_registry.ensure_task", return_value=None):
                with patch("ai.services.task_registry.dl_tree_path_map", return_value={}):
                    ctx = arm_runner._prepare_batch_run(
                        state, run_id, [self.task.node_id], [self._model()],
                        self.user.pk, "sid", ui_language="Русский", dl_test=True,
                        prompt_id=None, course_id=None, solve_file_extension="",
                        solve_prog_lang_name="", programming_language_id=self.lang.pk,
                        programming_language_name="Pascal", prompt_name="",
                        topic_id=self.topic.pk, topic_name="Тема", run_params={},
                        rerun=False, rerun_pairs=None, start_time=timezone.now(),
                    )
        self.assertIsNone(ctx)
        self.assertEqual(job["status"], "failed")
        self.assertIn("Нет задач или моделей", job["error_message"])
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_FAILED)
        state["log"].refresh_from_db()
        self.assertEqual(state["log"].error_message, "Нет задач или моделей для запуска")

    def test_prepare_batch_snapshot_prompt_fewshot_tree_path_and_cache(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        job = _make_job(run_id)
        state = {}
        calls = {"build": 0}

        def build_message(*args, **kwargs):
            calls["build"] += 1
            if calls["build"] == 1:
                raise RuntimeError("bad prompt")
            return "SOLVE MESSAGE"

        example = SimpleNamespace(task_node_id=123456, code="program sample;")
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch("ai.services.task_registry.ensure_task", return_value=self.task):
                with patch(
                    "ai.services.task_registry.dl_tree_path_map",
                    return_value={str(self.task.node_id): "Курс\\Папка\\Задача"},
                ):
                    with patch(
                        "ai.services.solution_cache.find_topic_example",
                        return_value=example,
                    ):
                        with patch.object(
                            arm_runner, "_build_solve_message", side_effect=build_message,
                        ):
                            ctx = arm_runner._prepare_batch_run(
                                state, run_id, [self.task.node_id], [self._model()],
                                self.user.pk, "sid", ui_language="Русский",
                                dl_test=True, prompt_id=self.prompt.pk, course_id=1,
                                solve_file_extension="", solve_prog_lang_name="",
                                programming_language_id=self.lang.pk,
                                programming_language_name="Pascal", prompt_name="",
                                topic_id=self.topic.pk, topic_name="Тема",
                                run_params={"run_name": "Run"}, rerun=False,
                                rerun_pairs=None, start_time=timezone.now(),
                                use_solution_examples=True,
                            )
        self.assertIsNotNone(ctx)
        tc = ctx["task_ctxs"][0]
        self.assertEqual(tc["solve_message"], "SOLVE MESSAGE")
        self.assertIn("~~~", tc["fewshot_block"])
        self.assertEqual(tc["tree_path"], "Курс\\Папка\\Задача")
        self.assertEqual(ctx["prompt_name_cache"][self.prompt.pk], "ПромптExtra")
        self.assertIn(
            "промпт не собрался — используется базовая инструкция",
            job["log_lines"][0]["text"],
        )
        self.assertEqual(job["total_pairs"], 1)
        self.task.refresh_from_db()
        self.assertEqual(self.task.tree_path, "Курс\\Папка\\Задача")
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.run_name, "Run")
        self.assertEqual(run.progress_total, 1)

    def test_prepare_fewshot_edge_branches_and_prompt_id_conversion(self):
        from ai.runners import arm_runner

        task2 = Task.objects.create(
            node_id=self.task.node_id + 1, task_id=self.task.task_id + 1,
            name="Task2", statement="Условие 2", topic=self.topic,
            programming_language=self.lang, file_extension=".pas",
        )
        task3 = Task.objects.create(
            node_id=self.task.node_id + 2, task_id=self.task.task_id + 2,
            name="Task3", statement="Условие 3", topic=None,
            programming_language=self.lang, file_extension=".pas",
        )

        def find_example(*args, **kwargs):
            if kwargs["topic_id"] == self.topic.pk:
                # Возвращает решение той же задачи → пример не подсовывается.
                return SimpleNamespace(task_node_id=self.task.node_id, code="self")
            return None

        run_id = uuid.uuid4().hex
        job = _make_job(run_id)
        state = {}
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch(
                "ai.services.task_registry.ensure_task", side_effect=[self.task, task2, task3],
            ):
                with patch("ai.services.task_registry.dl_tree_path_map", return_value={}):
                    with patch(
                        "ai.services.solution_cache.find_topic_example",
                        side_effect=find_example,
                    ):
                        with patch.object(
                            arm_runner, "_resolve_batch_prompt",
                            return_value="bad-int",
                        ):
                            ctx = arm_runner._prepare_batch_run(
                                state, run_id,
                                [self.task.node_id, task2.node_id, task3.node_id],
                                [self._model()], self.user.pk, "sid",
                                ui_language="Русский", dl_test=True,
                                prompt_id=None, course_id=None,
                                solve_file_extension="", solve_prog_lang_name="",
                                programming_language_id=self.lang.pk,
                                programming_language_name="Pascal", prompt_name="",
                                topic_id=None, topic_name="", run_params={},
                                rerun=False, rerun_pairs=None,
                                start_time=timezone.now(),
                            )
        by_name = {tc["task_name"]: tc for tc in ctx["task_ctxs"]}
        self.assertEqual(by_name["TaskExtra"]["fewshot_block"], "")
        # Кэш темы отдал пример TaskExtra — для Task2 это уже не «своя» задача.
        self.assertIn("self", by_name["Task2"]["fewshot_block"])
        # Без темы (topic_id=None, topic_name="") пример не ищется.
        self.assertEqual(by_name["Task3"]["fewshot_block"], "")
        self.assertIsNone(by_name["TaskExtra"]["prompt_id"])
        self.assertIsNone(by_name["Task3"]["topic_name"] or None)
        # Язык выведен из расширения, если у задачи нет языка? Здесь язык есть.
        self.assertEqual(by_name["Task3"]["prog_lang_name"], self.lang.language_name)

    def test_prepare_fewshot_exception_swallowed(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        job = _make_job(run_id)
        state = {}
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch("ai.services.task_registry.ensure_task", return_value=self.task):
                with patch("ai.services.task_registry.dl_tree_path_map", return_value={}):
                    with patch(
                        "ai.services.solution_cache.find_topic_example",
                        side_effect=RuntimeError("cache down"),
                    ):
                        ctx = arm_runner._prepare_batch_run(
                            state, run_id, [self.task.node_id], [self._model()],
                            self.user.pk, "sid", ui_language="Русский",
                            dl_test=True, prompt_id=None, course_id=None,
                            solve_file_extension="", solve_prog_lang_name="",
                            programming_language_id=self.lang.pk,
                            programming_language_name="Pascal", prompt_name="",
                            topic_id=None, topic_name="", run_params={},
                            rerun=False, rerun_pairs=None,
                            start_time=timezone.now(),
                        )
        self.assertEqual(ctx["task_ctxs"][0]["fewshot_block"], "")

    def test_prepare_rerun_reuses_existing_run(self):
        from ai.runners import arm_runner

        run = self._make_run(
            status=AIModelTestRun.STATUS_COMPLETED,
            finished_at=timezone.now(),
            error_message="old error",
        )
        run_id = run.run_id
        job = _make_job(run_id)
        state = {}
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch("ai.services.task_registry.ensure_task", return_value=self.task):
                with patch("ai.services.task_registry.dl_tree_path_map", return_value={}):
                    ctx = arm_runner._prepare_batch_run(
                        state, run_id, [self.task.node_id], [self._model()],
                        self.user.pk, "sid", ui_language="Русский", dl_test=True,
                        prompt_id=None, course_id=None, solve_file_extension="",
                        solve_prog_lang_name="", programming_language_id=self.lang.pk,
                        programming_language_name="Pascal", prompt_name="",
                        topic_id=None, topic_name="", run_params={}, rerun=True,
                        rerun_pairs={self.task.node_id: {"M"}},
                        start_time=timezone.now(),
                    )
        run.refresh_from_db()
        self.assertEqual(run.status, AIModelTestRun.STATUS_RUNNING)
        self.assertIn("нерешённых пар", run.message)
        self.assertIsNone(run.finished_at)
        self.assertEqual(ctx["rerun_pairs"], {self.task.node_id: {"M"}})
        self.assertEqual(state["log"].message, f"Batch solve rerun {run_id}")

    def test_prepare_prompt_debug_mode_snapshot_disabled(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        job = _make_job(run_id, run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG)
        state = {}
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch("ai.services.task_registry.ensure_task", return_value=self.task):
                with patch("ai.services.task_registry.dl_tree_path_map", return_value={}):
                    ctx = arm_runner._prepare_batch_run(
                        state, run_id, [self.task.node_id], [self._model()],
                        self.user.pk, "sid", ui_language="Русский", dl_test=True,
                        prompt_id=self.prompt.pk, course_id=None,
                        solve_file_extension="", solve_prog_lang_name="",
                        programming_language_id=self.lang.pk,
                        programming_language_name="Pascal", prompt_name="",
                        topic_id=None, topic_name="", run_params={}, rerun=False,
                        rerun_pairs=None, start_time=timezone.now(),
                        run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
                        prompt_attempts=3,
                    )
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.run_type, AIModelTestRun.RUN_TYPE_PROMPT_DEBUG)
        self.assertIn("Prompt debug", run.message)
        self.assertEqual(ctx["log"].mode, AIRequestLog.MODE_PROMPT_DEBUG)
        # Снимок сообщения для prompt_debug не строится.
        self.assertNotIn("solve_message", ctx["task_ctxs"][0])
        self.assertEqual(ctx["prompt_attempts"], 3)

    def test_acquire_dl_run_lock_variants(self):
        from ai.runners import arm_runner

        lock = threading.Lock()
        with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
            self.assertTrue(arm_runner._acquire_dl_run_lock(lock, "run"))
        lock.release()

        class _FakeLock:
            def __init__(self, acquire_result):
                self.acquire_result = acquire_result
                self.released = False
                self.acquire_calls = 0

            def acquire(self, timeout=None):
                self.acquire_calls += 1
                return self.acquire_result

            def release(self):
                self.released = True

        fake = _FakeLock(True)
        with patch.object(arm_runner, "_is_cancel_requested", return_value=True):
            self.assertFalse(arm_runner._acquire_dl_run_lock(fake, "run"))
        self.assertTrue(fake.released)

        fake_wait = _FakeLock(False)
        with patch.object(arm_runner, "_is_cancel_requested", return_value=True):
            self.assertFalse(arm_runner._acquire_dl_run_lock(fake_wait, "run"))
        self.assertEqual(fake_wait.acquire_calls, 1)

    def test_call_model_with_retries_cancel(self):
        from ai.runners import arm_runner

        async def handler(message, client_id):
            return ("ok", 1)

        ctx = self._batch_ctx()
        with patch.object(arm_runner, "_is_cancel_requested", return_value=True):
            response, seconds = arm_runner._call_model_with_retries(
                ctx, self._model(handler), "msg", "cid", "task",
            )
        self.assertIsNone(response)
        self.assertGreaterEqual(seconds, 0)

    def test_call_model_with_retries_provider_error_returns_last(self):
        from ai.runners import arm_runner

        calls = []

        async def handler(message, client_id):
            calls.append(message)
            return ("ошибка провайдера", 0, True)

        ctx = self._batch_ctx()
        logged = []
        with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
            with patch.object(
                arm_runner, "_append_run_log",
                lambda rid, text: logged.append(text),
            ):
                response, _ = arm_runner._call_model_with_retries(
                    ctx, self._model(handler), "msg", "cid", "TaskX",
                )
        self.assertEqual(len(calls), arm_runner._MODEL_ERROR_MAX_ATTEMPTS)
        self.assertTrue(arm_runner._is_model_error(response))
        self.assertEqual(len(logged), arm_runner._MODEL_ERROR_MAX_ATTEMPTS)
        self.assertIn("попыток 5", logged[-1])

    def test_call_model_with_retries_exception_reraises_after_attempts(self):
        from ai.runners import arm_runner

        calls = []

        async def handler(message, client_id):
            calls.append(message)
            raise RuntimeError("provider down")

        ctx = self._batch_ctx()
        with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
            with patch.object(arm_runner, "_append_run_log"):
                with self.assertRaisesMessage(RuntimeError, "provider down"):
                    arm_runner._call_model_with_retries(
                        ctx, self._model(handler), "msg", "cid", "TaskX",
                    )
        self.assertEqual(len(calls), arm_runner._MODEL_ERROR_MAX_ATTEMPTS)

    def test_mark_helpers_and_append_log(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        job = _make_job(run_id)
        job["model_progress"] = [
            {"model_key": "M", "status": "running", "done": 0, "total": 2,
             "current_task_node_id": "", "current_task_name": ""},
        ]
        task_ctx = {"node_id": 10, "task_name": "T"}
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            arm_runner._mark_batch_pair_started(run_id, 0, self._model(), task_ctx)
            self.assertEqual(job["current_task_node_id"], 10)
            self.assertEqual(job["model_progress"][0]["current_task_node_id"], 10)

            arm_runner._mark_batch_pair_failed(run_id, 0, RuntimeError("pair boom"))
            self.assertEqual(job["model_progress"][0]["pair_errors"], 1)
            self.assertEqual(job["model_progress"][0]["last_pair_error"], "pair boom")

            live = {"model_key": "M", "task_node_id": 10, "_live": True}
            arm_runner._mark_batch_pair_finished(run_id, 0, live)
            self.assertEqual(len(job["results"]), 1)
            self.assertEqual(job["completed_pairs"], 0)
            final = {"model_key": "M", "task_node_id": 10, "verdict": "solved"}
            arm_runner._mark_batch_pair_finished(run_id, 0, final)
            self.assertEqual(len(job["results"]), 1)
            self.assertEqual(job["results"][0], final)
            self.assertEqual(job["completed_pairs"], 1)
            # _live-строка заменена итоговой и в done не считается.
            self.assertEqual(job["model_progress"][0]["done"], 1)

            arm_runner._mark_batch_model_finished(run_id, 0)
            self.assertEqual(job["model_progress"][0]["status"], "done")
            self.assertEqual(job["completed_models"], 1)

            arm_runner._mark_batch_model_failed(run_id, 0)
            self.assertEqual(job["model_progress"][0]["status"], "error")

            arm_runner._append_run_log(run_id, "hello")
            self.assertEqual(job["log_lines"][-1]["text"], "hello")
            arm_runner._append_run_log(run_id, "")
            arm_runner._append_run_log("missing", "text")

        # Отсутствующий job и отсутствующая запись прогресса — no-op.
        arm_runner._mark_batch_pair_started("missing", 0, self._model(), task_ctx)
        arm_runner._mark_batch_pair_failed("missing", 0, RuntimeError("x"))
        arm_runner._mark_batch_pair_finished("missing", 0, final)
        arm_runner._mark_batch_model_finished("missing", 0)
        arm_runner._mark_batch_model_failed("missing", 0)
        self.assertIsNone(arm_runner._batch_progress_entry(job, 5))
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            arm_runner._mark_batch_pair_started(run_id, 9, self._model(), task_ctx)
            arm_runner._mark_batch_pair_failed(run_id, 9, RuntimeError("x"))

    def test_run_batch_model_loop_processor_exception_and_item_none(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        run = self._make_run(run_id=run_id)
        job = _make_job(run_id)
        job["model_progress"] = [{"model_key": "M", "status": "running", "done": 0,
                                 "total": 2, "current_task_node_id": "",
                                 "current_task_name": ""}]
        ctx = self._batch_ctx(run=run)
        task2 = Task.objects.create(
            node_id=self.task.node_id + 10, task_id=self.task.task_id + 10,
            name="TaskB", statement="B", topic=self.topic,
            programming_language=self.lang, file_extension=".pas",
        )
        tc2 = dict(ctx["task_ctxs"][0], task=task2, node_id=task2.node_id,
                   task_name=task2.name)
        ctx["task_ctxs"] = [ctx["task_ctxs"][0], tc2]
        ctx["execution_ctxs"] = list(ctx["task_ctxs"])
        calls = []

        def processor(ctx_, tc, model, dl_lock, context_block=""):
            calls.append(tc["node_id"])
            if tc["node_id"] == self.task.node_id:
                raise RuntimeError("pair exploded")
            return None

        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(
                arm_runner, "_PAIR_PROCESSORS",
                {AIModelTestRun.RUN_TYPE_BATCH: processor},
            ):
                arm_runner._run_batch_model_loop(ctx, self._model(), 0, threading.Lock())
        self.assertEqual(len(calls), 2)
        self.assertEqual(job["model_progress"][0]["pair_errors"], 1)
        self.assertEqual(job["model_progress"][0]["status"], "done")
        self.assertTrue(any("сбой пары" in line["text"] for line in job["log_lines"]))

    def test_run_batch_model_loop_memory_trim_and_rerun_filter(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        job = _make_job(run_id)
        job["model_progress"] = [{"model_key": "M", "status": "running", "done": 0,
                                 "total": 7, "current_task_node_id": "",
                                 "current_task_name": ""}]
        ctx = self._batch_ctx()
        tasks = []
        for idx in range(7):
            task = Task.objects.create(
                node_id=self.task.node_id + 100 + idx,
                task_id=self.task.task_id + 100 + idx,
                name=f"Memory{idx}", statement="S", topic=self.topic,
                programming_language=self.lang, file_extension=".pas",
            )
            tasks.append(task)
        ctx["task_ctxs"] = [
            dict(ctx["task_ctxs"][0], task=task, node_id=task.node_id,
                 task_name=task.name, fewshot_block="FEWSHOT" if idx == 0 else "")
            for idx, task in enumerate(tasks)
        ]
        ctx["execution_ctxs"] = list(ctx["task_ctxs"])
        seen_contexts = []

        def processor(ctx_, tc, model, dl_lock, context_block=""):
            seen_contexts.append(context_block)
            return {
                "model_key": "M", "model_title": "Model",
                "task_node_id": tc["node_id"], "verdict": "failed",
                "failure_reason_label": "Ошибка",
            }

        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(
                arm_runner, "_PAIR_PROCESSORS",
                {AIModelTestRun.RUN_TYPE_BATCH: processor},
            ):
                arm_runner._run_batch_model_loop(ctx, self._model(), 0, threading.Lock())
        self.assertEqual(len(seen_contexts), 7)
        self.assertIn("FEWSHOT", seen_contexts[0])
        # Память ограничена 5 записями: в последнем контексте нет Memory0.
        self.assertNotIn("Memory0", seen_contexts[-1])
        self.assertIn("Memory5", seen_contexts[-1])

        # Перезапуск: задача без модели в rerun_pairs пропускается.
        ctx2 = self._batch_ctx(rerun_pairs={tasks[0].node_id: {"M"}})
        ctx2["task_ctxs"] = list(ctx["task_ctxs"])
        ctx2["execution_ctxs"] = list(ctx["task_ctxs"])
        calls2 = []
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(
                arm_runner, "_PAIR_PROCESSORS",
                {AIModelTestRun.RUN_TYPE_BATCH: lambda *a, **k: calls2.append(1) or None},
            ):
                arm_runner._run_batch_model_loop(ctx2, self._model(), 0, threading.Lock())
        self.assertEqual(len(calls2), 1)

    def test_run_batch_model_loop_cancel_wait_and_outer_exception(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        run = self._make_run(run_id=run_id)
        job = _make_job(run_id)
        job["model_progress"] = [{"model_key": "M", "status": "running", "done": 0,
                                 "total": 1, "current_task_node_id": "",
                                 "current_task_name": ""}]
        ctx = self._batch_ctx(run=run)
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(arm_runner, "_is_cancel_requested", return_value=True):
                with patch.object(
                    arm_runner, "_PAIR_PROCESSORS",
                    {AIModelTestRun.RUN_TYPE_BATCH: lambda *a, **k: self.fail("no")},
                ):
                    arm_runner._run_batch_model_loop(ctx, self._model(), 0, threading.Lock())
            with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
                with patch.object(arm_runner, "_wait_resume", return_value=False):
                    with patch.object(
                        arm_runner, "_PAIR_PROCESSORS",
                        {AIModelTestRun.RUN_TYPE_BATCH: lambda *a, **k: self.fail("no")},
                    ):
                        arm_runner._run_batch_model_loop(ctx, self._model(), 0, threading.Lock())
            with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
                with patch.object(arm_runner, "_wait_resume", return_value=True):
                    with patch.object(
                        arm_runner, "_publish_pair_started",
                        side_effect=RuntimeError("publish boom"),
                    ):
                        arm_runner._run_batch_model_loop(ctx, self._model(), 0, threading.Lock())
        self.assertEqual(job["model_progress"][0]["status"], "error")

    def test_run_batch_job_worker_cancel_pre_start(self):
        from ai.runners import arm_runner

        run = self._make_run()
        run_id = run.run_id
        job = _make_job(run_id, cancel_requested=True)
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(arm_runner, "_prepare_batch_run") as prep:
                arm_runner._run_batch_job_worker(
                    run_id, [self.task.node_id], [self._model()],
                    self.user.pk, "sid",
                )
        prep.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, AIModelTestRun.STATUS_CANCELLED)
        self.assertEqual(run.error_message, "Прервано пользователем")

    def test_run_batch_job_worker_prepare_none_returns(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        job = _make_job(run_id)
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
                with patch.object(arm_runner, "_prepare_batch_run", return_value=None):
                    with patch.object(arm_runner, "_finalize_batch_run") as fin:
                        arm_runner._run_batch_job_worker(
                            run_id, [self.task.node_id], [self._model()],
                            self.user.pk, "sid",
                        )
        fin.assert_not_called()

    def test_run_batch_job_worker_outer_exception_marks_state_failed(self):
        from ai.runners import arm_runner

        run = self._make_run()
        run_id = run.run_id
        log = AIRequestLog.objects.create(
            user=self.user, source=AIRequestLog.SOURCE_ARM,
            mode=AIRequestLog.MODE_BATCH_SOLVE, message="batch log",
            sent_at=timezone.now(),
        )
        job = _make_job(run_id)

        def failing_prepare(state, *args, **kwargs):
            state["test_run"] = run
            state["log"] = log
            raise RuntimeError("prepare exploded")

        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
                with patch.object(arm_runner, "_prepare_batch_run", side_effect=failing_prepare):
                    arm_runner._run_batch_job_worker(
                        run_id, [self.task.node_id], [self._model()],
                        self.user.pk, "sid",
                    )
        self.assertEqual(job["status"], "failed")
        self.assertIn("prepare exploded", job["error_message"])
        run.refresh_from_db()
        self.assertEqual(run.status, AIModelTestRun.STATUS_FAILED)
        self.assertIn("prepare exploded", run.error_message)
        log.refresh_from_db()
        self.assertEqual(log.status, AIRequestLog.STATUS_ERROR)
        self.assertIn("prepare exploded", log.error_message)

    def test_run_batch_job_worker_single_inline_and_multi_threads(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        ctx = self._batch_ctx()
        job = _make_job(run_id)
        loop_calls = []
        fin_calls = []

        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
                with patch.object(arm_runner, "_prepare_batch_run", return_value=ctx):
                    with patch.object(
                        arm_runner, "_run_batch_model_loop",
                        side_effect=lambda c, m, i, l: loop_calls.append((m["key"], i)),
                    ):
                        with patch.object(
                            arm_runner, "_finalize_batch_run",
                            side_effect=lambda *a, **k: fin_calls.append(k),
                        ):
                            arm_runner._run_batch_job_worker(
                                run_id, [self.task.node_id], [self._model()],
                                self.user.pk, "sid",
                            )
        self.assertEqual(loop_calls, [("M", 0)])
        self.assertEqual(len(fin_calls), 1)

        created_threads = []

        class _FakeThread:
            def __init__(self, target=None, args=(), kwargs=None, **kw):
                self.target = target
                self.args = args
                self.kwargs = kwargs
                self.kw = kw
                self.started = False
                self.joined = False
                created_threads.append(self)

            def start(self):
                self.started = True

            def join(self):
                self.joined = True

        pd_ctx = self._batch_ctx(
            run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
            prompt_attempts=2,
        )
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
                with patch.object(arm_runner, "_prepare_batch_run", return_value=pd_ctx):
                    with patch.object(arm_runner.threading, "Thread", _FakeThread):
                        with patch.object(
                            arm_runner, "_run_prompt_debug_verification_loop",
                        ) as verify:
                            with patch.object(arm_runner, "_finalize_batch_run"):
                                arm_runner._run_batch_job_worker(
                                    run_id, [self.task.node_id],
                                    [self._model(key="M1", title="M1"),
                                     self._model(key="M2", title="M2")],
                                    self.user.pk, "sid",
                                    run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
                                    prompt_attempts=2,
                                )
        # 2 model-потока + 2 потока проверочной фазы.
        self.assertEqual(len(created_threads), 4)
        self.assertTrue(all(t.started and t.joined for t in created_threads))
        self.assertIn("arm-batch-", created_threads[0].kw["name"])
        self.assertIn("prompt-debug-verify", created_threads[2].kw["name"])
        self.assertIn("prompt-debug-verify", created_threads[3].kw["name"])
        self.assertEqual(verify.call_count, 0)


class ArmBatchPairExtraTests(_BatchFixtureMixin, TestCase):
    PAS_CODE = "```pascal\nprogram p;\nbegin\nend.\n```"

    def setUp(self):
        self._make_fixture()

    def _run_pair(self, response, *, retry_handler=None, ctx=None, task_ctx=None,
                  cancel=False, dl_result=None, acquire=True, save_solution=False,
                  collect=None, fetch_result=None):
        from ai.runners import arm_runner

        ctx = ctx or self._batch_ctx()
        task_ctx = task_ctx or ctx["task_ctxs"][0]
        model = self._model(handler=retry_handler)
        patches = [
            patch.object(arm_runner, "_call_model_with_retries",
                         return_value=(response, 0.1)),
            patch.object(arm_runner, "_save_batch_task_solution",
                         return_value=save_solution),
            patch("ai.services.find_error_collector.collect_from_arm_result",
                  side_effect=collect or (lambda *a, **k: None)),
            patch.object(arm_runner, "_is_cancel_requested", return_value=cancel),
        ]
        if dl_result is not None:
            patches.append(patch.object(arm_runner, "_test_solution_on_dl",
                                        return_value=dl_result))
        if fetch_result is not None:
            patches.append(patch.object(arm_runner, "fetch_failed_test_data",
                                        return_value=fetch_result))
        if not acquire:
            patches.append(patch.object(arm_runner, "_acquire_dl_run_lock",
                                        return_value=False))
        for p in patches:
            p.start()
        try:
            result = arm_runner._process_batch_pair(
                ctx, task_ctx, model, threading.Lock(),
            )
        finally:
            for p in reversed(patches):
                p.stop()
        return result, ctx, task_ctx, model

    def test_model_error_response_written_as_model_error(self):
        from ai.runners import arm_runner

        result, ctx, _, _ = self._run_pair(
            ("таймаут провайдера", 0, True),
        )
        self.assertEqual(result["verdict"], "failed")
        self.assertEqual(result["status"], "error")
        self.assertEqual(result["failure_reason"],
                         arm_runner._REASON_MODEL_ERROR)
        self.assertIn("таймаут", result["dl_error"])
        row = AIModelTestResult.objects.get(pk=result["result_id"])
        self.assertEqual(row.failure_reason, arm_runner._REASON_MODEL_ERROR)
        self.assertEqual(row.status, "error")
        self.assertEqual(row.verdict, "failed")

    def test_no_code_retry_exception_keeps_first_response(self):
        from ai.runners import arm_runner

        async def retry(message, client_id):
            raise RuntimeError("retry provider down")

        ctx = self._batch_ctx()
        with patch.object(
            arm_runner, "_batch_solve_handler",
            side_effect=RuntimeError("handler boom"),
        ):
            result, _, _, _ = self._run_pair(
                ("просто текст без кода", 5, False), ctx=ctx,
            )
        self.assertEqual(result["failure_reason"],
                         arm_runner._REASON_NO_CODE)
        self.assertIn("Не удалось извлечь код", result["dl_comment"])
        self.assertFalse(result["truncated"])

    def test_retry_model_error_sets_model_error_reason(self):
        from ai.runners import arm_runner

        async def retry(message, client_id):
            return ("сбой на повторе", 0, True)

        result, _, _, _ = self._run_pair(
            ("без кода", 2, False), retry_handler=retry,
        )
        self.assertEqual(result["failure_reason"],
                         arm_runner._REASON_MODEL_ERROR)
        self.assertIn("повторной попытке", result["dl_comment"])

    def test_retry_empty_and_truncated_marks_no_code_truncated(self):
        from ai.runners import arm_runner

        async def retry(message, client_id):
            return ("   ", 0, False, True)

        result, _, _, _ = self._run_pair(
            ("текст без кода", 1, False, True), retry_handler=retry,
        )
        self.assertEqual(result["failure_reason"],
                         arm_runner._REASON_NO_CODE)
        self.assertTrue(result["truncated"])
        self.assertIn("оборван лимитом", result["dl_comment"])

    def test_retry_succeeds_and_gets_cut_instruction(self):
        from ai.runners import arm_runner

        seen = {}

        async def retry(message, client_id):
            seen["message"] = message
            return (self.PAS_CODE, 10, False)

        result, _, _, _ = self._run_pair(
            ("обрыв без кода", 1, False, True), retry_handler=retry,
            dl_result={"verdict": "solved", "comment": "", "queue_id": 5},
        )
        self.assertEqual(result["verdict"], "solved")
        self.assertIn(arm_runner._CUT_RETRY_INSTRUCTION["en"], seen["message"])
        self.assertEqual(result["dl_queue_id"], 5)

    def test_junk_gate_skips_dl_and_reports_comment(self):
        from ai.runners import arm_runner

        async def retry(message, client_id):
            return ("[ВСТАВЬТЕ ВАШ КОД]", 0, False)

        ctx = self._batch_ctx()
        tc = dict(ctx["task_ctxs"][0], effective_ext=".mpc", prog_lang_name="C-MPA",
                  solve_message="реши")
        with patch("ai.runners.arm_runner._extract_code_from_response",
                   side_effect=["JUNKPROG", ""]):
            result, _, _, _ = self._run_pair(
                ("junk", 1, False), retry_handler=retry,
                ctx=ctx, task_ctx=tc,
            )
        self.assertEqual(result["failure_reason"],
                         arm_runner._REASON_NO_CODE)
        self.assertIn("нет структурных маркеров", result["dl_comment"])

    def test_incomplete_truncated_code_skips_dl(self):
        from ai.runners import arm_runner

        async def retry(message, client_id):
            return ("int main() {", 1, False, True)

        ctx = self._batch_ctx()
        tc = dict(ctx["task_ctxs"][0], effective_ext=".mpc", prog_lang_name="C-MPA",
                  solve_message="реши")
        with patch.object(arm_runner, "has_language_marker", return_value=True):
            result, _, _, _ = self._run_pair(
                ("int main() {", 1, False, True), retry_handler=retry,
                ctx=ctx, task_ctx=tc,
            )
        self.assertEqual(result["verdict"], "failed")
        self.assertEqual(result["failure_reason"],
                         arm_runner._REASON_NO_CODE)
        self.assertEqual(result["dl_comment"],
                         "Модель не успела вывести код — ответ оборван лимитом генерации")

    def test_solved_dl_saves_solution_and_uses_override_context(self):
        from ai.runners import arm_runner

        ctx = self._batch_ctx(save_solutions=True)
        tc = dict(
            ctx["task_ctxs"][0],
            solve_message_override="OVERRIDE",
            prompt_id=self.prompt.pk,
        )
        ctx["prompt_name_cache"][self.prompt.pk] = "КэшИмя"
        captured = {}

        with patch.object(
            arm_runner, "_inject_solve_context",
            side_effect=lambda msg, block, lang: captured.update(
                {"msg": msg, "block": block, "lang": lang}) or "INJECTED",
        ):
            with patch.object(
                arm_runner, "_call_model_with_retries",
                side_effect=lambda c, m, msg, cid, label: captured.update(
                    {"sent": msg}) or ((self.PAS_CODE, 12, False, False, 34), 0.2),
            ):
                with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
                    with patch.object(arm_runner, "_save_batch_task_solution",
                                      return_value=True) as save:
                        with patch.object(
                            arm_runner, "_test_solution_on_dl",
                            return_value={
                                "verdict": "solved", "comment": "OK",
                                "queue_id": 77,
                                "delta_id": 3, "delta_name": "Дельта",
                            },
                        ):
                            result = arm_runner._process_batch_pair(
                                ctx, tc, self._model(), threading.Lock(),
                                context_block="MEMORY BLOCK",
                            )
        self.assertEqual(captured["msg"], "OVERRIDE")
        self.assertEqual(captured["block"], "MEMORY BLOCK")
        self.assertEqual(captured["sent"], "INJECTED")
        self.assertEqual(result["verdict"], "solved")
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["tokens"], 12)
        self.assertEqual(result["tokens_prompt"], 34)
        self.assertEqual(result["delta_id"], 3)
        self.assertEqual(result["delta_name"], "Дельта")
        self.assertEqual(result["prompt_id"], self.prompt.pk)
        self.assertEqual(result["prompt_name"], "КэшИмя")
        self.assertTrue(result["saved_solution"])
        save.assert_called_once()
        row = AIModelTestResult.objects.get(pk=result["result_id"])
        self.assertEqual(row.prompt_id, self.prompt.pk)
        self.assertEqual(row.prompt_name, "КэшИмя")
        self.assertEqual(row.delta_name, "Дельта")
        self.assertEqual(row.code, "program p;\nbegin\nend.")
        self.assertEqual(row.verdict, "solved")

    def test_failed_dl_unauthorized_fetches_test_data_and_collector_error_swallowed(self):
        from ai.runners import arm_runner

        fetch_calls = []

        with patch.object(
            arm_runner, "fetch_failed_test_data",
            side_effect=lambda session, queue_id, comment: fetch_calls.append(
                (session, queue_id, comment)) or [{"input": "1", "output": "2"}],
        ):
            result, _, _, _ = self._run_pair(
                (self.PAS_CODE, 3, False),
                dl_result={
                    "verdict": "failed", "comment": "401", "unauthorized": True,
                    "queue_id": 9, "submit_error": "HTTP 401",
                },
                collect=RuntimeError("collector down"),
            )
        self.assertEqual(result["verdict"], "failed")
        self.assertEqual(result["failure_reason"],
                         arm_runner._REASON_DL_UNAUTHORIZED)
        self.assertIn("HTTP 401", result["dl_error"])
        self.assertIn("сессия", result["dl_error"].lower())
        self.assertEqual(fetch_calls, [("DLSID-1", 9, "401")])
        self.assertEqual(result["dl_test_data"], [{"input": "1", "output": "2"}])

    def test_empty_extension_marks_undefined_without_dl(self):
        from ai.runners import arm_runner

        result, _, _, _ = self._run_pair(
            (self.PAS_CODE, 3, False),
            dl_result={"verdict": "solved"},
        )
        # effective_ext .pas из фикстуры — значит DL шёл; проверим пустой отдельно.
        ctx2 = self._batch_ctx()
        tc = dict(ctx2["task_ctxs"][0], effective_ext="", solve_message="реши")
        async def retry(message, client_id):
            return ("", 0, False)
        result2, _, _, _ = self._run_pair(
            ("no code", 1, False), retry_handler=retry, ctx=ctx2, task_ctx=tc,
        )
        self.assertEqual(result2["failure_reason"],
                         arm_runner._REASON_NO_CODE)
        async def retry2(message, client_id):
            return (self.PAS_CODE, 1, False)
        # Пустое расширение при извлечённом коде: DL не запускается.
        tc2 = dict(tc, effective_ext="")
        with patch("ai.runners.arm_runner._extract_code_from_response",
                   return_value="program p; begin end."):
            result3, _, _, _ = self._run_pair(
                ("x", 1, False), retry_handler=retry2, ctx=ctx2, task_ctx=tc2,
            )
        self.assertEqual(result3["verdict"], "failed")
        self.assertIn("Не задано расширение", result3["dl_comment"])
        self.assertEqual(result["verdict"], "solved")

    def test_cancel_points_return_none(self):
        from ai.runners import arm_runner

        result, _, _, _ = self._run_pair(None)
        self.assertIsNone(result)

        result2, _, _, _ = self._run_pair(
            (self.PAS_CODE, 3, False),
            dl_result={"verdict": "solved"},
            acquire=False,
        )
        self.assertIsNone(result2)

        result3, _, _, _ = self._run_pair(
            (self.PAS_CODE, 3, False),
            dl_result={"verdict": "solved", "cancelled": True},
        )
        self.assertIsNone(result3)
        self.assertFalse(AIModelTestResult.objects.exists())

        # Отмена перед автоповтором «без кода».
        with patch.object(arm_runner, "_is_cancel_requested", return_value=True):
            result4, _, _, _ = self._run_pair(("нет кода", 1, False),
                                              cancel=True)
        self.assertIsNone(result4)
        self.assertFalse(AIModelTestResult.objects.exists())

    def test_dl_comment_failure_reason_fallback_undefined(self):
        from ai.runners import arm_runner

        result, _, _, _ = self._run_pair(
            (self.PAS_CODE, 3, False),
            dl_result={"verdict": "failed", "comment": "неизвестно", "queue_id": 0},
        )
        self.assertEqual(result["failure_reason"], arm_runner._REASON_UNDEFINED)
        self.assertEqual(result["dl_queue_id"], 0)


class ArmPromptDebugExtraTests(_BatchFixtureMixin, TestCase):
    def setUp(self):
        self._make_fixture()

    def _pd_ctx(self, **overrides):
        run = overrides.pop("run", None) or self._make_run(
            run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
        )
        ctx = self._batch_ctx(
            run=run, run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
            prompt_attempts=3,
            prompt_debug_payloads={},
            prompt_debug_skipped=set(),
        )
        ctx["task_ctxs"][0]["prompt_id"] = self.prompt.pk
        ctx.update(overrides)
        return ctx

    def _failed_item(self, **overrides):
        item = {
            "result_id": None,
            "model_key": "M", "model_title": "Model",
            "task_node_id": self.task.node_id, "task_name": self.task.name,
            "verdict": "failed", "status": "error",
            "failure_reason": "compile_error",
            "failure_reason_label": "Ошибка компиляции",
            "dl_comment": "compilation error",
            "code": "program p;", "raw_response": "raw",
            "dl_test_data": [], "duration": 0.25, "tokens": 7,
            "tokens_prompt": 3, "prompt_id": self.prompt.pk,
            "prompt_name": "ПромптExtra",
        }
        item.update(overrides)
        return item

    def test_load_prompt_and_edit_permission_branches(self):
        from ai.runners import arm_runner

        self.assertIsNone(arm_runner._load_prompt_for_debug(None))
        self.assertIsNone(arm_runner._load_prompt_for_debug("abc"))
        self.assertIsNone(arm_runner._load_prompt_for_debug(999999))
        loaded = arm_runner._load_prompt_for_debug(str(self.prompt.pk))
        self.assertEqual(loaded.pk, self.prompt.pk)

        with patch("ai.admin.permissions.can_edit_prompt",
                   side_effect=RuntimeError("acl down")):
            self.assertFalse(arm_runner._can_edit_prompt_for_debug(self.user, self.prompt))
        with patch("ai.admin.permissions.can_edit_prompt", return_value=True):
            self.assertTrue(arm_runner._can_edit_prompt_for_debug(self.user, self.prompt))

    def test_prompt_debug_text_pending_and_header(self):
        from ai.runners import arm_runner
        from ai.services.prompt_debug import PROMPT_DEBUG_HEADER

        ctx = self._pd_ctx()
        tc = ctx["task_ctxs"][0]
        text = arm_runner._prompt_debug_text(self.prompt, tc, self.task, [])
        self.assertIn("PROMPT", text)
        self.assertNotIn(PROMPT_DEBUG_HEADER, text)

        # Дополнение, уже присутствующее в тексте (с иным регистром/пробелами),
        # повторно не добавляется; новое добавляется с заголовком.
        already = " ".join(text.split()[:3])
        result = arm_runner._prompt_debug_text(
            self.prompt, tc, self.task, [already, "Новое правило", "  ", "Новое   правило"],
        )
        self.assertIn(PROMPT_DEBUG_HEADER, result)
        self.assertEqual(result.count("Новое правило"), 1)
        # Дедуп идёт только против текста промпта, не внутри pending:
        # «Новое   правило» с иными пробелами добавляется отдельной строкой.
        self.assertTrue(result.endswith("- Новое   правило"))

        # Заголовок уже есть — не дублируется.
        prompt2 = self.prompt
        prompt2.prompt_text_en = "БАЗА\n\n" + PROMPT_DEBUG_HEADER + "\n- Старое"
        prompt2.save(update_fields=["prompt_text_en"])
        result2 = arm_runner._prompt_debug_text(prompt2, tc, self.task, ["Ещё"])
        self.assertEqual(result2.count(PROMPT_DEBUG_HEADER), 1)
        self.assertIn("- Старое", result2)
        self.assertTrue(result2.endswith("- Ещё"))

    def test_accumulate_usage_and_labels(self):
        from ai.runners import arm_runner

        usage = {"duration": 1.1, "tokens": 10, "prompt_tokens": 4}
        out = arm_runner._accumulate_usage(
            usage, duration=0.25, tokens=3, prompt_tokens=2,
        )
        self.assertIs(out, usage)
        self.assertEqual(usage, {"duration": 1.35, "tokens": 13, "prompt_tokens": 6})
        self.assertEqual(arm_runner._prompt_debug_attempt_label(2, 5), "2/5")
        self.assertEqual(arm_runner._prompt_debug_attempt_label(2, 0),
                         "2 (без ограничения)")
        self.assertEqual(arm_runner._prompt_debug_loop_limit(None), 0)
        self.assertEqual(arm_runner._prompt_debug_loop_limit("bad"), 0)
        self.assertEqual(arm_runner._prompt_debug_loop_limit("-2"), 0)
        self.assertEqual(arm_runner._prompt_debug_loop_limit("4"), 4)

    def test_propose_prompt_addition_branches(self):
        from ai.runners import arm_runner

        ctx = self._pd_ctx()
        tc = ctx["task_ctxs"][0]
        model = self._model()
        item = self._failed_item()

        with patch.object(arm_runner, "_call_model_with_retries",
                          side_effect=RuntimeError("editor exploded")):
            addition, usage, error = arm_runner._propose_prompt_addition(
                ctx, model, tc, item, "PROMPT",
            )
        self.assertEqual(addition, "")
        self.assertEqual(error, "editor exploded")
        self.assertEqual(usage["duration"], 0.0)

        with patch.object(arm_runner, "_call_model_with_retries",
                          return_value=(None, 0.5)):
            addition, usage, error = arm_runner._propose_prompt_addition(
                ctx, model, tc, item, "PROMPT",
            )
        self.assertEqual((addition, error), ("", ""))
        self.assertEqual(usage["duration"], 0.5)

        with patch.object(arm_runner, "_call_model_with_retries",
                          return_value=(("```\nдобавь правило\n```", 11, False, False, 22), 0.3)):
            with patch("ai.services.prompt_debug.sanitize_addition",
                       return_value="добавь правило"):
                addition, usage, error = arm_runner._propose_prompt_addition(
                    ctx, model, tc, item, "PROMPT",
                )
        self.assertEqual(addition, "добавь правило")
        self.assertEqual(error, "")
        self.assertEqual(usage, {"duration": 0.3, "tokens": 11, "prompt_tokens": 22})

    def test_skip_requests_and_live_helpers(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        run = self._make_run(run_id=run_id,
                             run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG)
        ctx = self._pd_ctx(run=run)
        job = _make_job(run_id, run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG)
        job["model_progress"] = [
            {"model_key": "M1", "current_task_node_id": self.task.node_id},
            {"model_key": "M2", "current_task_node_id": self.task.node_id},
            {"model_key": "M3", "current_task_node_id": ""},
        ]
        self.assertFalse(arm_runner._is_pair_skip_requested(
            run_id, "M1", self.task.node_id))
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            self.assertEqual(arm_runner.request_prompt_debug_skip(run_id), 2)
            self.assertEqual(arm_runner.request_prompt_debug_skip(run_id), 0)
            self.assertTrue(arm_runner._is_pair_skip_requested(
                run_id, "M1", self.task.node_id))
        # Не prompt_debug job — 0.
        job["run_type"] = AIModelTestRun.RUN_TYPE_BATCH
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            self.assertEqual(arm_runner.request_prompt_debug_skip(run_id), 0)
        self.assertEqual(arm_runner.request_prompt_debug_skip("missing"), 0)

        item = {"model_key": "M", "task_node_id": self.task.node_id,
                "prompt_debug": {"attempts": []}}
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            arm_runner._publish_live_result(run_id, item)
            self.assertTrue(job["results"][0]["_live"])
            self.assertEqual(job["results"][0]["prompt_debug"], {"attempts": []})
            item2 = dict(item, prompt_debug={"attempts": [{"attempt": 1}]})
            arm_runner._publish_live_result(run_id, item2)
            self.assertEqual(len(job["results"]), 1)
            self.assertEqual(len(job["results"][0]["prompt_debug"]["attempts"]), 1)

            tc = ctx["task_ctxs"][0]
            arm_runner._publish_pair_started(ctx, tc, self._model())
            live = job["results"][0]
            self.assertEqual(live["status"], "running")
            self.assertTrue(live["has_prompt_debug"])
            self.assertEqual(live["prompt_debug"]["prompt_id"], self.prompt.pk)
            # Повторная публикация заменяет, а не задваивает.
            arm_runner._publish_pair_started(ctx, tc, self._model())
            self.assertEqual(len(job["results"]), 1)
            arm_runner._drop_live_pair(run_id, self._model(), tc)
            self.assertEqual(job["results"], [])
        arm_runner._publish_live_result("missing", item)
        arm_runner._publish_pair_started(ctx, ctx["task_ctxs"][0], self._model())
        arm_runner._drop_live_pair("missing", self._model(), ctx["task_ctxs"][0])

    def test_store_payload_and_write_skipped(self):
        from ai.runners import arm_runner
        from ai.services.prompt_debug import empty_payload

        ctx = self._pd_ctx()
        tc = ctx["task_ctxs"][0]
        model = self._model()
        payload = empty_payload(prompt=self.prompt, max_attempts=3)
        payload["usage"] = {"duration": 0.4, "tokens": 8, "prompt_tokens": 2}

        # Без result_id и без строки в БД: payload всё равно кладётся в ctx.
        item = {"model_key": "M", "task_node_id": self.task.node_id,
                "prompt_debug": {}, "result_id": None}
        arm_runner._store_prompt_debug_payload(ctx, tc, model, item, payload)
        self.assertEqual(ctx["prompt_debug_payloads"][("M", self.task.node_id)], payload)
        self.assertIsNone(item["result_id"])

        # С существующей строкой БД — update + поля item.
        row = AIModelTestResult.objects.create(
            run=ctx["test_run"], model_key="M", task=self.task,
            model_title="Model", status="error", verdict="failed",
        )
        item["result_id"] = row.pk
        arm_runner._store_prompt_debug_payload(ctx, tc, model, item, payload)
        row.refresh_from_db()
        self.assertEqual(row.prompt_debug, payload)
        self.assertEqual(row.duration_seconds, 0.4)
        self.assertEqual(row.tokens, 8)
        self.assertEqual(row.tokens_prompt, 2)
        self.assertEqual(item["duration"], 0.4)

        # result_id не передан, но строка находится по ключу.
        item_none = {"model_key": "M", "task_node_id": self.task.node_id}
        arm_runner._store_prompt_debug_payload(ctx, tc, model, item_none, payload)
        self.assertEqual(item_none["result_id"], row.pk)

        skipped = arm_runner._write_prompt_debug_skipped(
            ctx, tc, model, threading.Lock(), "нет прав", self.prompt,
        )
        self.assertTrue(skipped["skipped"])
        self.assertEqual(skipped["verdict"], arm_runner._VERDICT_SKIPPED)
        self.assertEqual(skipped["failure_reason"], arm_runner._REASON_SKIPPED)
        self.assertIn(("M", self.task.node_id), ctx["prompt_debug_skipped"])
        row2 = AIModelTestResult.objects.get(run=ctx["test_run"], model_key="M", task=self.task)
        self.assertEqual(row2.verdict, arm_runner._VERDICT_SKIPPED)
        self.assertEqual(row2.prompt_debug["skip_reason"], "нет прав")

    def test_attempts_solved_first_and_cancelled(self):
        from ai.runners import arm_runner
        from ai.services.prompt_debug import empty_payload

        ctx = self._pd_ctx()
        tc = ctx["task_ctxs"][0]
        model = self._model()
        payload = empty_payload(prompt=self.prompt, max_attempts=3)
        state = {"item": None, "solved": False, "additions": [], "cancelled": False}
        solved_item = self._failed_item(verdict="solved", status="ok",
                                        failure_reason="", dl_comment="")
        captured = {}

        def fake_process(attempt_ctx, pair_ctx, m, lock):
            captured["save"] = attempt_ctx["save_solutions"]
            captured["override"] = pair_ctx["solve_message_override"]
            return solved_item

        with patch.object(arm_runner, "_process_batch_pair", side_effect=fake_process):
            with patch.object(arm_runner, "_load_prompt_for_debug", return_value=self.prompt):
                arm_runner._run_prompt_debug_attempts(
                    ctx, tc, model, threading.Lock(), self.prompt, payload, state,
                )
        self.assertTrue(state["solved"])
        self.assertFalse(captured["save"])
        self.assertIn("Сложите a и b", captured["override"])
        self.assertEqual(len(payload["attempts"]), 1)
        self.assertEqual(payload["usage"]["tokens"], 7)
        self.assertEqual(payload["usage"]["duration"], 0.25)

        state2 = {"item": None, "solved": False, "additions": [], "cancelled": False}
        payload2 = empty_payload(prompt=self.prompt, max_attempts=3)
        with patch.object(arm_runner, "_process_batch_pair", return_value=None):
            arm_runner._run_prompt_debug_attempts(
                ctx, tc, model, threading.Lock(), self.prompt, payload2, state2,
            )
        self.assertTrue(state2["cancelled"])
        self.assertEqual(payload2["attempts"], [])

    def test_attempts_limit_skip_non_dl_and_editor_errors(self):
        from ai.runners import arm_runner
        from ai.services.prompt_debug import empty_payload

        ctx = self._pd_ctx()
        tc = ctx["task_ctxs"][0]
        model = self._model()
        failed = self._failed_item()

        def run(payload, state, **patches):
            with patch.object(arm_runner, "_process_batch_pair", return_value=failed):
                for target, kwargs in patches.items():
                    pass
                with patch.object(arm_runner, "_append_run_log"):
                    arm_runner._run_prompt_debug_attempts(
                        ctx, tc, model, threading.Lock(), self.prompt, payload, state,
                    )

        # Лимит 1.
        payload = empty_payload(prompt=self.prompt, max_attempts=1)
        state = {"item": None, "solved": False, "additions": [], "cancelled": False}
        with patch.object(arm_runner, "_append_run_log"):
            with patch.object(arm_runner, "_process_batch_pair", return_value=failed):
                arm_runner._run_prompt_debug_attempts(
                    ctx, tc, model, threading.Lock(), self.prompt, payload, state,
                )
        self.assertIn("Исчерпан лимит", payload["stopped"])
        self.assertEqual(len(payload["attempts"]), 1)

        # Пропуск по кнопке «Далее» (лимит без ограничения).
        payload = empty_payload(prompt=self.prompt, max_attempts=0)
        state = {"item": None, "solved": False, "additions": [], "cancelled": False}
        with patch.object(arm_runner, "_append_run_log"):
            with patch.object(arm_runner, "_process_batch_pair", return_value=failed):
                with patch.object(arm_runner, "_is_pair_skip_requested", return_value=True):
                    arm_runner._run_prompt_debug_attempts(
                        ctx, tc, model, threading.Lock(), self.prompt, payload, state,
                    )
        self.assertTrue(payload["stopped_by_user"])
        self.assertIn("Далее", payload["stopped"])

        # Нет dl_comment → правка не поможет; модель-ошибка тоже.
        for item_override, expected in [
            ({"dl_comment": ""}, "Ошибка компиляции"),
            ({"failure_reason": arm_runner._REASON_MODEL_ERROR,
              "failure_reason_label": "Сбой модели"}, "Сбой модели"),
            ({"failure_reason": arm_runner._REASON_DL_UNAUTHORIZED,
              "failure_reason_label": "Сессия истекла"}, "Сессия истекла"),
        ]:
            payload = empty_payload(prompt=self.prompt, max_attempts=0)
            state = {"item": None, "solved": False, "additions": [], "cancelled": False}
            with patch.object(arm_runner, "_append_run_log"):
                with patch.object(arm_runner, "_process_batch_pair",
                                  return_value=self._failed_item(**item_override)):
                    arm_runner._run_prompt_debug_attempts(
                        ctx, tc, model, threading.Lock(), self.prompt, payload, state,
                    )
            self.assertIn(expected, payload["stopped"])

        # Ошибка редактора.
        payload = empty_payload(prompt=self.prompt, max_attempts=0)
        state = {"item": None, "solved": False, "additions": [], "cancelled": False}
        with patch.object(arm_runner, "_append_run_log"):
            with patch.object(arm_runner, "_process_batch_pair", return_value=failed):
                with patch.object(arm_runner, "_propose_prompt_addition",
                                  return_value=("", {}, "boom")):
                    arm_runner._run_prompt_debug_attempts(
                        ctx, tc, model, threading.Lock(), self.prompt, payload, state,
                    )
        self.assertIn("Редактор промпта не ответил: boom", payload["stopped"])

        # Пустое дополнение.
        payload = empty_payload(prompt=self.prompt, max_attempts=0)
        state = {"item": None, "solved": False, "additions": [], "cancelled": False}
        with patch.object(arm_runner, "_append_run_log"):
            with patch.object(arm_runner, "_process_batch_pair", return_value=failed):
                with patch.object(arm_runner, "_propose_prompt_addition",
                                  return_value=("", {}, "")):
                    arm_runner._run_prompt_debug_attempts(
                        ctx, tc, model, threading.Lock(), self.prompt, payload, state,
                    )
        self.assertEqual(payload["stopped"], "Редактор не предложил дополнение")

    def test_attempts_addition_then_solved_stores_payload(self):
        from ai.runners import arm_runner
        from ai.services.prompt_debug import empty_payload

        ctx = self._pd_ctx()
        tc = ctx["task_ctxs"][0]
        model = self._model()
        payload = empty_payload(prompt=self.prompt, max_attempts=3)
        state = {"item": None, "solved": False, "additions": [], "cancelled": False}
        solved = self._failed_item(verdict="solved", status="ok",
                                   failure_reason="", dl_comment="")
        items = [self._failed_item(), solved]
        stored = []

        logs = []
        with patch.object(arm_runner, "_load_prompt_for_debug", return_value=self.prompt):
            with patch.object(arm_runner, "_process_batch_pair", side_effect=items):
                with patch.object(arm_runner, "_propose_prompt_addition",
                                  return_value=("ПРАВКА", {"duration": 0.1,
                                                           "tokens": 2,
                                                           "prompt_tokens": 1}, "")):
                    with patch.object(arm_runner, "_store_prompt_debug_payload",
                                      side_effect=lambda *a: stored.append(a)):
                        with patch.object(arm_runner, "_append_run_log",
                                          side_effect=lambda rid, text: logs.append(text)):
                            arm_runner._run_prompt_debug_attempts(
                                ctx, tc, model, threading.Lock(),
                                self.prompt, payload, state,
                            )
        self.assertTrue(state["solved"])
        self.assertEqual(state["additions"], ["ПРАВКА"])
        self.assertEqual(len(payload["attempts"]), 2)
        self.assertEqual(payload["attempts"][0]["addition"], "ПРАВКА")
        self.assertEqual(payload["usage"]["tokens"], 16)
        self.assertGreaterEqual(len(stored), 2)
        self.assertTrue(any("повтор 2/3" in line for line in logs))
        self.assertTrue(any("промпт дополнен" in line for line in logs))
        self.assertTrue(any("с попытки 2/3" in line for line in logs))

    def test_commit_prompt_additions_with_retry(self):
        from ai.runners import arm_runner

        with patch("ai.services.prompt_debug.commit_prompt_additions",
                   return_value=(True, "", {"appended": ["A"]})) as commit:
            ok, error, info = arm_runner._commit_prompt_additions_with_retry(
                self.prompt.pk, ["A"], self.user,
            )
        self.assertTrue(ok)
        self.assertEqual(info, {"appended": ["A"]})
        commit.assert_called_once()

        side = [RuntimeError("db lost"), (True, "", {"appended": ["B"]})]
        def flaky(*args, **kwargs):
            item = side.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        with patch("ai.services.prompt_debug.commit_prompt_additions", side_effect=flaky):
            ok, error, info = arm_runner._commit_prompt_additions_with_retry(
                self.prompt.pk, ["B"], self.user,
            )
        self.assertTrue(ok)

        with patch("ai.services.prompt_debug.commit_prompt_additions",
                   side_effect=RuntimeError("db down")):
            ok, error, info = arm_runner._commit_prompt_additions_with_retry(
                self.prompt.pk, ["C"], self.user,
            )
        self.assertFalse(ok)
        self.assertIn("Правки не записаны", error)
        self.assertEqual(info, {})

    def test_finish_pair_commit_success_failure_and_unsolved(self):
        from ai.runners import arm_runner
        from ai.services.prompt_debug import empty_payload

        ctx = self._pd_ctx()
        tc = ctx["task_ctxs"][0]
        model = self._model()
        payload = empty_payload(prompt=self.prompt, max_attempts=3)
        payload["attempts"] = [
            {"attempt": 1, "addition": "СТАРАЯ", "applied": False},
            {"attempt": 2, "addition": "ПОСЛЕДНЯЯ", "applied": False},
        ]
        state = {"item": self._failed_item(verdict="solved"),
                 "solved": True, "additions": ["СТАРАЯ", "ПОСЛЕДНЯЯ"],
                 "cancelled": False}
        with patch.object(arm_runner, "_commit_prompt_additions_with_retry",
                          return_value=(True, "", {"appended": ["ПОСЛЕДНЯЯ"],
                                                   "already_present": []})):
            with patch.object(arm_runner, "_store_prompt_debug_payload"):
                item = arm_runner._finish_prompt_debug_pair(
                    ctx, tc, model, payload, state,
                )
        self.assertIs(item, state["item"])
        self.assertTrue(payload["committed"])
        self.assertTrue(payload["attempts"][1]["applied"])
        self.assertFalse(payload["attempts"][0]["applied"])
        self.assertTrue(payload["attempts"][0]["ineffective"])

        payload2 = empty_payload(prompt=self.prompt, max_attempts=3)
        payload2["attempts"] = [{"attempt": 1, "addition": "A"}]
        state2 = {"item": self._failed_item(), "solved": True,
                  "additions": ["A"], "cancelled": False}
        with patch.object(arm_runner, "_commit_prompt_additions_with_retry",
                          return_value=(False, "сбой записи", {})):
            with patch.object(arm_runner, "_store_prompt_debug_payload"):
                arm_runner._finish_prompt_debug_pair(ctx, tc, model, payload2, state2)
        self.assertEqual(payload2["commit_error"], "сбой записи")
        self.assertFalse(payload2.get("committed", False))

        payload3 = empty_payload(prompt=self.prompt, max_attempts=3)
        payload3["attempts"] = [{"attempt": 1, "addition": "A"}]
        state3 = {"item": self._failed_item(), "solved": False,
                  "additions": ["A"], "cancelled": False}
        with patch.object(arm_runner, "_store_prompt_debug_payload"):
            arm_runner._finish_prompt_debug_pair(ctx, tc, model, payload3, state3)
        self.assertIn("Задача не решена", payload3["commit_error"])

        payload4 = empty_payload(prompt=self.prompt, max_attempts=3)
        state4 = {"item": None, "solved": False, "additions": ["A"],
                  "cancelled": True}
        with patch.object(arm_runner, "_commit_prompt_additions_with_retry") as commit:
            with patch.object(arm_runner, "_store_prompt_debug_payload"):
                out = arm_runner._finish_prompt_debug_pair(
                    ctx, tc, model, payload4, state4,
                )
        self.assertIsNone(out)
        commit.assert_not_called()
        self.assertEqual(payload4["commit_error"], "")

    def test_process_prompt_debug_pair_skip_and_normal_and_exception(self):
        from ai.runners import arm_runner

        ctx = self._pd_ctx()
        tc = ctx["task_ctxs"][0]
        model = self._model()

        # Нет промпта.
        tc_no_prompt = dict(tc, prompt_id=None)
        with patch.object(arm_runner, "_append_run_log"):
            item = arm_runner._process_prompt_debug_pair(
                ctx, tc_no_prompt, model, threading.Lock(),
            )
        self.assertTrue(item["skipped"])
        self.assertIn("нет привязки", item["short_response"])

        # Нет прав.
        ctx2 = self._pd_ctx()
        tc2 = ctx2["task_ctxs"][0]
        with patch.object(arm_runner, "_can_edit_prompt_for_debug", return_value=False):
            with patch.object(arm_runner, "_append_run_log"):
                item2 = arm_runner._process_prompt_debug_pair(
                    ctx2, tc2, model, threading.Lock(),
                )
        self.assertTrue(item2["skipped"])
        self.assertIn("нет прав", item2["short_response"])
        self.assertEqual(item2["prompt_id"], self.prompt.pk)

        # Нормальный путь: attempts + finish.
        ctx3 = self._pd_ctx()
        tc3 = ctx3["task_ctxs"][0]
        solved = self._failed_item(verdict="solved")
        with patch.object(arm_runner, "_can_edit_prompt_for_debug", return_value=True):
            with patch.object(arm_runner, "_run_prompt_debug_attempts") as attempts:
                with patch.object(arm_runner, "_finish_prompt_debug_pair",
                                  return_value="RESULT") as finish:
                    out = arm_runner._process_prompt_debug_pair(
                        ctx3, tc3, model, threading.Lock(),
                    )
        self.assertEqual(out, "RESULT")
        attempts.assert_called_once()
        finish.assert_called_once()

        # Исключение: payload помечается, store вызывается, результат — state item.
        ctx4 = self._pd_ctx()
        tc4 = ctx4["task_ctxs"][0]
        with patch.object(arm_runner, "_can_edit_prompt_for_debug", return_value=True):
            with patch.object(arm_runner, "_run_prompt_debug_attempts",
                              side_effect=RuntimeError("boom")):
                with patch.object(arm_runner, "_store_prompt_debug_payload") as store:
                    out4 = arm_runner._process_prompt_debug_pair(
                        ctx4, tc4, model, threading.Lock(),
                    )
        self.assertIsNone(out4)
        store.assert_called_once()
        payload_arg = store.call_args[0][4]
        self.assertIn("boom", payload_arg["stopped"])

        # Исключение + сбой store проглатывается.
        with patch.object(arm_runner, "_can_edit_prompt_for_debug", return_value=True):
            with patch.object(arm_runner, "_run_prompt_debug_attempts",
                              side_effect=RuntimeError("boom2")):
                with patch.object(arm_runner, "_store_prompt_debug_payload",
                                  side_effect=RuntimeError("store down")):
                    self.assertIsNone(arm_runner._process_prompt_debug_pair(
                        ctx4, tc4, model, threading.Lock(),
                    ))

    def test_attach_prompt_debug_verification_and_merge(self):
        from ai.runners import arm_runner
        from ai.services.prompt_debug import empty_payload

        ctx = self._pd_ctx()
        tc = ctx["task_ctxs"][0]
        model = self._model()
        row = AIModelTestResult.objects.create(
            run=ctx["test_run"], model_key="M", task=self.task,
            model_title="Model", status="error", verdict="failed",
        )
        # Нет payload в ctx и нет в БД → пустой payload с note.
        item = {
            "result_id": row.pk, "model_key": "M",
            "task_node_id": self.task.node_id, "verdict": "solved",
            "dl_comment": "OK", "dl_test_data": [], "duration": 0.5,
            "tokens": 9, "tokens_prompt": 4, "prompt_id": self.prompt.pk,
        }
        with patch.object(arm_runner, "_append_run_log"):
            out = arm_runner._attach_prompt_debug_verification(
                ctx, model, tc, item,
            )
        self.assertEqual(out["prompt_debug"]["verification"]["verdict"], "solved")
        self.assertIn("Основной проход", out["prompt_debug"]["note"])
        self.assertEqual(out["tokens"], 9)
        row.refresh_from_db()
        self.assertEqual(row.prompt_debug["verification"]["verdict"], "solved")
        self.assertEqual(row.tokens, 9)

        # Payload уже есть в ctx — usage аккумулируется.
        ctx["prompt_debug_payloads"][("M", self.task.node_id)] = {
            "usage": {"duration": 1.0, "tokens": 5, "prompt_tokens": 1},
        }
        item2 = dict(item, verdict="failed", dl_test_data=[{"t": 1}],
                     duration=0.25, tokens=2, tokens_prompt=3)
        with patch.object(arm_runner, "_append_run_log"):
            out2 = arm_runner._attach_prompt_debug_verification(
                ctx, model, tc, item2,
            )
        self.assertEqual(out2["prompt_debug"]["usage"],
                         {"duration": 1.25, "tokens": 7, "prompt_tokens": 4})
        self.assertEqual(out2["prompt_debug"]["verification"]["test_data"], [{"t": 1}])

        # DB fallback: ctx пуст — payload читается из строки БД (там итог out2)
        # и usage проверки прибавляется к нему.
        ctx["prompt_debug_payloads"].clear()
        item3 = dict(item2, result_id=row.pk)
        with patch.object(arm_runner, "_append_run_log"):
            out3 = arm_runner._attach_prompt_debug_verification(
                ctx, model, tc, item3,
            )
        # item2 мутирован attach'ем (duration=1.25), item3 скопирован с него.
        self.assertEqual(out3["prompt_debug"]["usage"],
                         {"duration": 2.5, "tokens": 14, "prompt_tokens": 8})
        self.assertEqual(out3["prompt_debug"]["verification"]["verdict"], "failed")

        # merge: пустой job no-op; замена существующей и добавление новой.
        arm_runner._merge_verification_item("missing", 0, item)
        run_id = uuid.uuid4().hex
        job = _make_job(run_id)
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            arm_runner._merge_verification_item(run_id, 0, item)
            self.assertEqual(len(job["results"]), 1)
            self.assertEqual(job["completed_pairs"], 1)
            replacement = dict(item, verdict="failed")
            arm_runner._merge_verification_item(run_id, 0, replacement)
            self.assertEqual(len(job["results"]), 1)
            self.assertEqual(job["results"][0]["verdict"], "failed")

    def test_verification_loop_branches_and_threads(self):
        from ai.runners import arm_runner

        run_id = uuid.uuid4().hex
        run = self._make_run(run_id=run_id,
                             run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG)
        ctx = self._pd_ctx(run=run)
        model = self._model()
        job = _make_job(run_id)
        job["model_progress"] = [{"model_key": "M", "status": "done",
                                 "current_task_node_id": "",
                                 "current_task_name": ""}]

        # Пропущенная пара + обычная пара.
        ctx["prompt_debug_skipped"] = {("M", self.task.node_id)}
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
                with patch.object(arm_runner, "_wait_resume", return_value=True):
                    with patch.object(arm_runner, "_process_batch_pair") as proc:
                        arm_runner._run_prompt_debug_verification_loop(
                            ctx, model, 0, threading.Lock(),
                        )
        proc.assert_not_called()
        self.assertTrue(job.get("verification_started"))
        self.assertEqual(job["model_progress"][0]["status"], "done")

        # Пара обработана: attach + merge; item None → break.
        ctx2 = self._pd_ctx(run=run)
        job2 = _make_job(run_id)
        job2["model_progress"] = [{"model_key": "M", "status": "done",
                                  "current_task_node_id": "",
                                  "current_task_name": ""}]
        items = [self._failed_item(), None]
        with patch.object(arm_runner, "_jobs", {run_id: job2}):
            with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
                with patch.object(arm_runner, "_wait_resume", return_value=True):
                    with patch.object(arm_runner, "_process_batch_pair", side_effect=items):
                        with patch.object(arm_runner, "_attach_prompt_debug_verification",
                                          side_effect=lambda c, m, t, i: i):
                            arm_runner._run_prompt_debug_verification_loop(
                                ctx2, model, 0, threading.Lock(),
                            )
        self.assertEqual(job2["model_progress"][0]["status"], "done")

        # Исключение в цикле → статус error.
        job3 = _make_job(run_id)
        job3["model_progress"] = [{"model_key": "M", "status": "running"}]
        with patch.object(arm_runner, "_jobs", {run_id: job3}):
            with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
                with patch.object(arm_runner, "_wait_resume", return_value=True):
                    with patch.object(arm_runner, "_process_batch_pair",
                                      side_effect=RuntimeError("verify boom")):
                        arm_runner._run_prompt_debug_verification_loop(
                            ctx2, model, 0, threading.Lock(),
                        )
        self.assertEqual(job3["model_progress"][0]["status"], "error")

        # _run_prompt_debug_verification: одна модель inline, две — потоки.
        ctx3 = self._pd_ctx(run=run)
        with patch.object(arm_runner, "_jobs", {run_id: _make_job(run_id)}):
            with patch.object(arm_runner, "_append_run_log"):
                with patch.object(arm_runner, "_run_prompt_debug_verification_loop") as loop:
                    arm_runner._run_prompt_debug_verification(
                        ctx3, [self._model()], threading.Lock(),
                    )
        loop.assert_called_once()

        created = []

        class _FakeThread:
            def __init__(self, target=None, args=(), kwargs=None, **kw):
                self.kw = kw
                created.append(self)
            def start(self):
                pass
            def join(self):
                pass

        ctx3["run_id"] = run_id
        with patch.object(arm_runner, "_jobs", {run_id: _make_job(run_id)}):
            with patch.object(arm_runner, "_append_run_log"):
                with patch.object(arm_runner.threading, "Thread", _FakeThread):
                    with patch.object(arm_runner,
                                      "_run_prompt_debug_verification_loop"):
                        arm_runner._run_prompt_debug_verification(
                            ctx3, [self._model(key="M1", title="M1"),
                                   self._model(key="M2", title="M2")],
                            threading.Lock(),
                        )
        self.assertEqual(len(created), 2)
        self.assertIn("prompt-debug-verify", created[0].kw["name"])


class ArmSnapshotStartersExtraTests(_BatchFixtureMixin, TestCase):
    def setUp(self):
        self._make_fixture()

    def _handlers(self, keys=("Web_M1",)):
        return {
            key: {"title": key.replace("Web_", "Model "), "handler": lambda *a: None}
            for key in keys
        }

    def _fake_threads(self, created):
        class _FakeThread:
            def __init__(self, target=None, args=(), kwargs=None, **kw):
                self.target = target
                self.args = args
                self.kwargs = kwargs
                self.kw = kw
                created.append(self)
            def start(self):
                self.started = True
            def join(self):
                pass
        return _FakeThread

    def test_make_batch_job_and_sort_and_light_item(self):
        from ai.runners import arm_runner

        job = arm_runner._make_batch_job(
            run_id="r1", user_id=self.user.pk,
            run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
            prompt_attempts="3", ordered_models=[self._model()],
            total_pairs=4, run_name="  Name  ", topic_id=self.topic.pk,
            topic_name="  Topic  ", run_params={"a": 1}, now_ts=10.0,
            executor="worker",
        )
        self.assertEqual(job["prompt_attempts"], 3)
        self.assertEqual(job["run_name"], "Name")
        self.assertEqual(job["topic_name"], "Topic")
        self.assertEqual(job["current_model_key"], "M")
        self.assertEqual(job["executor"], "worker")

        empty = arm_runner._make_batch_job(
            run_id="r2", user_id=1, run_type="batch", prompt_attempts=None,
            ordered_models=[], total_pairs=0, run_name=None,
            topic_id=None, topic_name=None, run_params=None, now_ts=1.0,
        )
        self.assertEqual(empty["current_model_key"], "")
        self.assertEqual(empty["prompt_attempts"], 0)

        results = [
            {"result_id": "bad", "updated_ts": "bad"},
            {"result_id": 5, "updated_ts": 100.0},
            {"result_id": 9, "updated_ts": 100.0},
            {"result_id": 2, "updated_ts": 200.0},
        ]
        ordered = arm_runner._sort_results_fresh_first(results)
        self.assertEqual([r["result_id"] for r in ordered], [2, 9, 5, "bad"])
        self.assertEqual(arm_runner._sort_results_fresh_first(None), [])

        item = {
            "model_key": "M", "raw_response": "big", "code": "big",
            "short_response": "x", "dl_comment": "c", "dl_error": "e",
            "result_id": 1,
            "prompt_debug": {
                "committed": True,
                "attempts": [{"attempt": 1, "verdict": "failed", "addition": "A"},
                             {"attempt": 2, "verdict": "solved", "addition": ""}],
                "verification": {"verdict": "solved"},
            },
        }
        light = arm_runner._light_batch_result_item(item)
        self.assertTrue(light["lazy_body"])
        self.assertTrue(light["has_prompt_debug"])
        self.assertEqual(light["prompt_debug_state"]["committed"], True)
        self.assertEqual(light["prompt_debug_state"]["fixed"], True)
        self.assertEqual(light["prompt_debug_state"]["last_verdict"], "solved")
        for key in ("raw_response", "code", "short_response", "dl_comment",
                    "dl_error", "prompt_debug"):
            self.assertNotIn(key, light)

    def test_batch_results_from_db_light_full_and_taskless(self):
        from ai.runners import arm_runner

        run = self._make_run()
        with_task = AIModelTestResult.objects.create(
            run=run, model_key="M", model_title="Model", task=self.task,
            status="ok", verdict="solved", tokens=10, tokens_prompt=4,
            duration_seconds=1.5, short_response="short", raw_response="raw",
            code="code", dl_comment="comment", dl_error="err",
            dl_test_data='[{"x":1}]', delta_id=2, delta_name="D",
            file_extension_snapshot="", topic_id_snapshot=self.topic.pk,
            topic_name_snapshot="Тема", prog_lang_snapshot="Pascal",
            prompt_id=self.prompt.pk, prompt_name="Промпт",
            prompt_debug={"committed": False, "attempts": []},
        )
        taskless = AIModelTestResult.objects.create(
            run=run, model_key="M2", model_title="Model2", task=None,
            status="error", verdict=None,
            updated_at=timezone.now(),
        )
        light = arm_runner._batch_results_from_db(run, light=True)
        by_key = {r["model_key"]: r for r in light}
        l1 = by_key["M"]
        self.assertTrue(l1["lazy_body"])
        self.assertTrue(l1["has_test_data"])
        self.assertEqual(l1["file_extension"], ".pas")
        self.assertEqual(l1["prompt_name"], "Промпт")
        self.assertTrue(l1["has_prompt_debug"])
        self.assertNotIn("raw_response", l1)
        l2 = by_key["M2"]
        self.assertEqual(l2["task_node_id"], "")
        self.assertEqual(l2["task_name"], "")
        self.assertIsNone(l2["dl_url"])
        self.assertEqual(l2["verdict"], "failed")

        full = arm_runner._batch_results_from_db(run, light=False)
        f1 = next(r for r in full if r["model_key"] == "M")
        self.assertEqual(f1["raw_response"], "raw")
        self.assertEqual(f1["dl_test_data"], [{"x": 1}])
        self.assertEqual(f1["task_node_id"], self.task.node_id)
        f2 = next(r for r in full if r["model_key"] == "M2")
        self.assertEqual(f2["task_node_id"], "")
        self.assertIsNone(f2["dl_url"])

    def test_snapshot_from_test_run_batch_prompt_debug_and_single(self):
        from ai.runners import arm_runner

        run = self._make_run(
            run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
            status=AIModelTestRun.STATUS_COMPLETED,
            finished_at=timezone.now(),
            heartbeat_at=timezone.now(),
            progress_total=3,
            progress_done=1,
            total_models=1,
            topic_id=self.topic.pk,
            topic_name="Тема",
            run_name="",
            run_params={"run_name": "ParamsName"},
            report={"log_lines": [{"ts": 1.0, "text": "line"}],
                    "prompt_debug": {"prompts_updated": 2,
                                     "committed_pairs": 1,
                                     "fixed": 1, "fixed_by_topic": [],
                                     "skipped_pairs": 0,
                                     "verification": {"checked": 1,
                                                      "solved": 1,
                                                      "failed": 0,
                                                      "regressed": 0}}},
        )
        AIModelTestResult.objects.create(
            run=run, model_key="M", model_title="Model", task=self.task,
            status="ok", verdict="solved",
        )
        live_job = _make_job(
            run.run_id,
            current_model_key="LIVE", current_model_title="Live",
            current_task_node_id=77, current_task_name="LiveTask",
            model_progress=[{"model_key": "M", "status": "done"}],
            results=[{"model_key": "M", "task_node_id": self.task.node_id,
                      "verdict": "solved", "status": "ok"}],
        )
        with patch.object(arm_runner, "_jobs", {run.run_id: live_job}):
            snap = arm_runner._snapshot_from_test_run(run, light_results=True)
        self.assertEqual(snap["status"], "completed")
        self.assertEqual(snap["run_name"], "ParamsName")
        self.assertEqual(snap["current_model_key"], "LIVE")
        self.assertEqual(snap["current_task_name"], "LiveTask")
        self.assertEqual(snap["model_progress"], [{"model_key": "M", "status": "done"}])
        self.assertEqual(snap["total_pairs"], 3)
        self.assertEqual(snap["completed_pairs"], 1)
        self.assertEqual(snap["report"]["prompt_debug"]["prompts_updated"], 2)
        self.assertEqual(snap["report"]["log_lines"][0]["text"], "line")
        self.assertEqual(snap["run_type"], AIModelTestRun.RUN_TYPE_PROMPT_DEBUG)
        self.assertTrue(snap["results"][0]["lazy_body"])

        # Single failed run.
        single = self._make_run(
            run_type="single", status=AIModelTestRun.STATUS_FAILED,
            finished_at=timezone.now(), total_models=2,
            error_message="",
        )
        AIModelTestResult.objects.create(
            run=single, model_key="M", model_title="Model", status="error",
            short_response="bad", raw_response="raw", tokens=2,
            duration_seconds=0.5,
        )
        snap2 = arm_runner._snapshot_from_test_run(single)
        self.assertEqual(snap2["run_type"], "single")
        self.assertEqual(snap2["status"], "failed")
        self.assertEqual(snap2["error_message"], "ARM процесс завершился с ошибкой")
        self.assertEqual(snap2["completed_models"], 1)
        self.assertIn("report", snap2)
        self.assertEqual(snap2["total_models"], 2)

        # Batch failed with no error message → default text; no live job.
        failed_batch = self._make_run(
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_FAILED,
            finished_at=timezone.now(), error_message="",
        )
        snap3 = arm_runner._snapshot_from_test_run(failed_batch)
        self.assertEqual(snap3["error_message"], "Batch solve завершился с ошибкой")

    def test_start_batch_solve_run_validations_and_inline(self):
        from ai.runners import arm_runner

        with patch.object(arm_runner, "get_runtime_model_handlers", return_value={}):
            run_id, err = arm_runner.start_batch_solve_run(
                [self.task.node_id], ["Web_M1"], self.user.pk, "sid",
            )
        self.assertIsNone(run_id)
        self.assertIn("Нет доступных моделей", err)

        handlers = self._handlers()
        with patch.object(arm_runner, "get_runtime_model_handlers", return_value=handlers):
            with patch.object(arm_runner, "is_arm_solve_model", return_value=True):
                run_id, err = arm_runner.start_batch_solve_run(
                    [], ["Web_M1"], self.user.pk, "sid",
                )
                self.assertIsNone(run_id)
                self.assertIn("Не выбрано ни одной задачи", err)
                run_id, err = arm_runner.start_batch_solve_run(
                    [self.task.node_id], ["Web_M1"], self.user.pk, "",
                )
                self.assertIsNone(run_id)
                self.assertIn("Нет DLSID", err)

                created = []
                with patch.object(arm_runner.threading, "Thread",
                                  self._fake_threads(created)):
                    with patch.object(arm_runner, "_jobs", {}):
                        run_id, err = arm_runner.start_batch_solve_run(
                            [self.task.node_id], ["Web_M1"], self.user.pk,
                            "sid", executor="bogus", run_name="  R  ",
                        )
        self.assertEqual(err, "")
        self.assertIsNotNone(run_id)
        self.assertEqual(len(created), 1)
        self.assertTrue(created[0].started)
        self.assertIn("arm-batch-run-", created[0].kw["name"])
        self.assertEqual(created[0].kwargs["run_name"], "R")
        self.assertEqual(created[0].kwargs["run_params"]["node_ids"],
                         [self.task.node_id])

    def test_start_batch_solve_worker_auto_enqueue_and_fallback(self):
        from ai.runners import arm_runner

        handlers = self._handlers()
        run_id_out = {}

        with patch.object(arm_runner, "get_runtime_model_handlers", return_value=handlers):
            with patch.object(arm_runner, "is_arm_solve_model", return_value=True):
                with patch.dict(os.environ, {"AI_ARM_WORKER": "1"}):
                    with patch("ai.services.job_queue.worker_alive", return_value=True):
                        with patch("ai.services.job_queue.enqueue", return_value=True) as enq:
                            with patch.object(arm_runner, "_jobs", {}):
                                run_id, err = arm_runner.start_batch_solve_run(
                                    [self.task.node_id], ["Web_M1"], self.user.pk,
                                    "sid", executor="auto",
                                )
        self.assertEqual(err, "")
        enq.assert_called_once()
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.executor, AIModelTestRun.EXECUTOR_WORKER)
        self.assertEqual(run.status, AIModelTestRun.STATUS_RUNNING)

        created = []
        with patch.object(arm_runner, "get_runtime_model_handlers", return_value=handlers):
            with patch.object(arm_runner, "is_arm_solve_model", return_value=True):
                with patch.dict(os.environ, {"AI_ARM_WORKER": "1"}):
                    with patch("ai.services.job_queue.worker_alive", return_value=True):
                        with patch("ai.services.job_queue.enqueue", return_value=False):
                            with patch.object(arm_runner.threading, "Thread",
                                              self._fake_threads(created)):
                                with patch.object(arm_runner, "_jobs", {}) as jobs:
                                    run_id2, err2 = arm_runner.start_batch_solve_run(
                                        [self.task.node_id], ["Web_M1"],
                                        self.user.pk, "sid", executor="auto",
                                    )
                                    self.assertIn(run_id2, jobs)
        self.assertEqual(err2, "")
        self.assertEqual(len(created), 1)
        run2 = AIModelTestRun.objects.get(run_id=run_id2)
        self.assertEqual(run2.executor, AIModelTestRun.EXECUTOR_INLINE)

    def test_collect_unsolved_and_rerun_validations(self):
        from ai.runners import arm_runner

        run = self._make_run(
            status=AIModelTestRun.STATUS_COMPLETED,
            run_params={"run_name": "Base", "ui_language": "English",
                        "dl_test": False, "prompt_id": "5",
                        "course_id": 3, "file_extension": ".pas",
                        "language_id": self.lang.pk, "topic_id": self.topic.pk,
                        "record_stats": True, "save_solutions": True,
                        "use_solution_examples": False, "delta": "D",
                        "file_name": "f.pas"},
            programming_language_name="Pascal",
            prompt_name="Prompt",
            topic_name="Topic",
        )
        AIModelTestResult.objects.create(
            run=run, model_key="Web_M1", model_title="M1", task=self.task,
            status="ok", verdict="solved",
        )
        AIModelTestResult.objects.create(
            run=run, model_key="Web_M2", model_title="M2", task=self.task,
            status="error", verdict="failed",
        )
        # Строка без модели пропускается collect_unsolved_pairs.
        AIModelTestResult.objects.create(
            run=run, model_key="", model_title="Bad", task=None,
            status="error", verdict="failed",
        )
        node_ids, pairs = arm_runner.collect_unsolved_pairs(run)
        self.assertEqual(node_ids, [self.task.node_id])
        self.assertEqual(pairs, {self.task.node_id: {"Web_M2"}})

        # Валидации start_batch_rerun_pairs.
        self.assertIsNone(arm_runner.start_batch_rerun_pairs("", self.user.pk, "sid")[0])
        self.assertIsNone(arm_runner.start_batch_rerun_pairs("rid", self.user.pk, "")[0])
        self.assertEqual(arm_runner.start_batch_rerun_pairs(
            "missing", self.user.pk, "sid")[1], "Прогон не найден")

        pd_run = self._make_run(run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
                                status=AIModelTestRun.STATUS_COMPLETED)
        self.assertIn("недоступен для отладки промтов",
                      arm_runner.start_batch_rerun_pairs(
                          pd_run.run_id, self.user.pk, "sid")[1])

        running = self._make_run(status=AIModelTestRun.STATUS_PAUSED)
        self.assertIn("ещё выполняется", arm_runner.start_batch_rerun_pairs(
            running.run_id, self.user.pk, "sid")[1])

        live_id = self._make_run(
            status=AIModelTestRun.STATUS_COMPLETED,
        ).run_id
        live_job = _make_job(live_id, status="running")
        with patch.object(arm_runner, "_jobs", {live_id: live_job}):
            self.assertIn("ещё выполняется", arm_runner.start_batch_rerun_pairs(
                live_id, self.user.pk, "sid")[1])

        all_solved = self._make_run(status=AIModelTestRun.STATUS_COMPLETED)
        AIModelTestResult.objects.create(
            run=all_solved, model_key="M", model_title="M",
            task=self.task, status="ok", verdict="solved",
        )
        self.assertEqual(arm_runner.start_batch_rerun_pairs(
            all_solved.run_id, self.user.pk, "sid")[1],
            "Все пары решены — перезапускать нечего")

        # Недоступные модели: ни одной доступной.
        with patch.object(arm_runner, "get_runtime_model_handlers", return_value={}):
            out = arm_runner.start_batch_rerun_pairs(run.run_id, self.user.pk, "sid")
        self.assertIsNone(out[0])
        self.assertIn("Нет доступных моделей", out[1])
        self.assertEqual(out[2], ["Web_M2"])

    def test_start_batch_rerun_success_with_dropped_models(self):
        from ai.runners import arm_runner

        run = self._make_run(
            status=AIModelTestRun.STATUS_COMPLETED,
            run_params={"run_name": "Base", "ui_language": "English",
                        "dl_test": False, "prompt_id": "5"},
            programming_language_name="Pascal",
            prompt_name="Prompt",
            topic_name="Topic",
        )
        AIModelTestResult.objects.create(
            run=run, model_key="Web_M1", model_title="M1", task=self.task,
            status="error", verdict="failed",
        )
        AIModelTestResult.objects.create(
            run=run, model_key="Web_Gone", model_title="Gone", task=self.task,
            status="error", verdict="failed",
        )
        handlers = self._handlers(("Web_M1",))
        created = []
        with patch.object(arm_runner, "get_runtime_model_handlers", return_value=handlers):
            with patch.object(arm_runner, "is_arm_solve_model", return_value=True):
                with patch.object(arm_runner.threading, "Thread",
                                  self._fake_threads(created)):
                    with patch.object(arm_runner, "_jobs", {}) as jobs:
                        run_id, err, dropped = arm_runner.start_batch_rerun_pairs(
                            run.run_id, self.user.pk, "sid",
                        )
                        self.assertIn(run_id, jobs)
                        job = jobs[run_id]
        self.assertEqual(run_id, run.run_id)
        self.assertEqual(err, "")
        self.assertEqual(dropped, ["Web_Gone"])
        self.assertTrue(job["rerun"])
        self.assertEqual(job["run_name"], "Base · перезапуск")
        self.assertEqual(job["total_pairs"], 1)
        self.assertEqual(len(created), 1)
        self.assertEqual(created[0].kwargs["rerun_pairs"],
                         {self.task.node_id: {"Web_M1"}})
        self.assertFalse(created[0].kwargs["dl_test"])
        self.assertEqual(created[0].kwargs["delta"], "")
        self.assertTrue(created[0].kwargs["use_solution_examples"])
        self.assertIn("arm-batch-rerun-", created[0].kw["name"])

    def test_orphan_and_reap_helpers(self):
        from ai.runners import arm_runner

        run = self._make_run(status=AIModelTestRun.STATUS_RUNNING)
        out = arm_runner._mark_orphaned_run_failed(run)
        self.assertEqual(out.status, AIModelTestRun.STATUS_FAILED)
        self.assertEqual(out.error_message, "Процесс потерян (перезапуск сервера)")
        run.refresh_from_db()
        self.assertEqual(run.status, AIModelTestRun.STATUS_FAILED)

        old = timezone.now() - timedelta(seconds=2000)
        stale = self._make_run(
            status=AIModelTestRun.STATUS_RUNNING,
            executor=AIModelTestRun.EXECUTOR_WORKER,
            heartbeat_at=old,
        )
        fresh = self._make_run(
            status=AIModelTestRun.STATUS_RUNNING,
            executor=AIModelTestRun.EXECUTOR_WORKER,
            heartbeat_at=timezone.now(),
        )
        with patch("ai.services.job_queue.queued_ids", return_value=None):
            self.assertEqual(arm_runner.reap_lost_worker_runs(), 0)
        with patch("ai.services.job_queue.queued_ids", return_value=[stale.run_id]):
            self.assertEqual(arm_runner.reap_lost_worker_runs(), 0)
        with patch("ai.services.job_queue.queued_ids", return_value=[]):
            self.assertEqual(arm_runner.reap_lost_worker_runs(), 1)
        stale.refresh_from_db()
        fresh.refresh_from_db()
        self.assertEqual(stale.status, AIModelTestRun.STATUS_FAILED)
        self.assertEqual(stale.error_message,
                         "Процесс потерян (worker перезапущен)")
        self.assertEqual(fresh.status, AIModelTestRun.STATUS_RUNNING)
        with patch("ai.services.job_queue.queued_ids", return_value=[]):
            self.assertEqual(arm_runner.reap_lost_worker_runs(), 0)

    def test_rerun_snapshot_missing_db_and_merge(self):
        from ai.runners import arm_runner

        live_items = [{"model_key": "M", "task_node_id": self.task.node_id,
                       "updated_ts": 5.0}]
        missing_job = {"run_id": "missing", "status": "running",
                       "results": [{"stale": True}]}
        snap = arm_runner._rerun_snapshot(missing_job, live_items, True)
        self.assertEqual(snap["results"], live_items)
        self.assertNotIn("stale", snap)

        run = self._make_run(status=AIModelTestRun.STATUS_RUNNING)
        AIModelTestResult.objects.create(
            run=run, model_key="M", model_title="Model", task=self.task,
            status="error", verdict="failed",
        )
        job = {"run_id": run.run_id, "status": "running",
               "results": [{"stale": True}]}
        live = {"model_key": "M", "task_node_id": self.task.node_id,
                "model_title": "Model", "status": "ok", "verdict": "solved",
                "updated_ts": 999.0}
        snap2 = arm_runner._rerun_snapshot(job, [live], True)
        self.assertEqual(len(snap2["results"]), 1)
        self.assertEqual(snap2["results"][0]["verdict"], "solved")
        self.assertIn("report", snap2)
        self.assertNotIn("stale", snap2)

    def test_get_arm_run_snapshot_branches(self):
        from ai.runners import arm_runner

        self.assertIsNone(arm_runner.get_arm_run_snapshot(""))
        self.assertIsNone(arm_runner.get_arm_run_snapshot("missing"))

        run_id = uuid.uuid4().hex
        run = self._make_run(run_id=run_id)
        AIModelTestResult.objects.create(
            run=run, model_key="M", model_title="Model", task=self.task,
            status="ok", verdict="solved", raw_response="raw",
            updated_at=timezone.now(),
        )
        # Живой job: light без deepcopy + interim report.
        job = _make_job(run_id, status="running")
        job["results"] = [{
            "model_key": "M", "task_node_id": self.task.node_id,
            "model_title": "Model", "status": "ok", "verdict": "solved",
            "raw_response": "raw", "updated_ts": 1.0,
        }]
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            snap = arm_runner.get_arm_run_snapshot(run_id, light_results=True)
            full = arm_runner.get_arm_run_snapshot(run_id, light_results=False)
        self.assertTrue(snap["results"][0]["lazy_body"])
        self.assertIsNotNone(snap["report"])
        self.assertEqual(full["results"][0]["raw_response"], "raw")
        self.assertIsNot(full, job)

        # Rerun live job → merge с БД.
        rerun_id = uuid.uuid4().hex
        rerun_run = self._make_run(run_id=rerun_id)
        AIModelTestResult.objects.create(
            run=rerun_run, model_key="M", model_title="Model", task=self.task,
            status="error", verdict="failed",
        )
        rjob = _make_job(rerun_id, status="running", rerun=True)
        rjob["results"] = [{"model_key": "M",
                            "task_node_id": self.task.node_id,
                            "status": "ok", "verdict": "solved",
                            "updated_ts": 2.0}]
        with patch.object(arm_runner, "_jobs", {rerun_id: rjob}):
            rsnap = arm_runner.get_arm_run_snapshot(rerun_id, light_results=True)
        self.assertEqual(rsnap["results"][0]["verdict"], "solved")

        # DB orphan inline RUNNING → auto-heal FAILED.
        orphan = self._make_run(status=AIModelTestRun.STATUS_RUNNING,
                                executor=AIModelTestRun.EXECUTOR_INLINE)
        with patch.object(arm_runner, "_jobs", {}):
            osnap = arm_runner.get_arm_run_snapshot(orphan.run_id)
        self.assertEqual(osnap["status"], "failed")
        self.assertIn("Процесс потерян", osnap["error_message"])

        # Worker fresh heartbeat → остаётся running.
        fresh = self._make_run(
            status=AIModelTestRun.STATUS_RUNNING,
            executor=AIModelTestRun.EXECUTOR_WORKER,
            heartbeat_at=timezone.now(),
        )
        with patch.object(arm_runner, "_jobs", {}):
            fsnap = arm_runner.get_arm_run_snapshot(fresh.run_id)
        self.assertEqual(fsnap["status"], "running")

        # Worker old heartbeat → failed.
        old = self._make_run(
            status=AIModelTestRun.STATUS_RUNNING,
            executor=AIModelTestRun.EXECUTOR_WORKER,
            heartbeat_at=timezone.now() - timedelta(seconds=1000),
        )
        with patch.object(arm_runner, "_jobs", {}):
            oldsnap = arm_runner.get_arm_run_snapshot(old.run_id)
        self.assertEqual(oldsnap["status"], "failed")

        # PAUSED не самоисцеляется.
        paused = self._make_run(status=AIModelTestRun.STATUS_PAUSED)
        with patch.object(arm_runner, "_jobs", {}):
            psnap = arm_runner.get_arm_run_snapshot(paused.run_id)
        self.assertEqual(psnap["status"], "paused")

    def test_latest_and_list_user_runs(self):
        from ai.runners import arm_runner

        self.assertIsNone(arm_runner.get_latest_batch_run_snapshot(None))
        self.assertIsNone(arm_runner.get_latest_batch_run_snapshot(self.user.pk))

        older = self._make_run(
            started_at=timezone.now() - timedelta(minutes=5),
            status=AIModelTestRun.STATUS_COMPLETED,
            finished_at=timezone.now(),
        )
        latest = self._make_run(
            status=AIModelTestRun.STATUS_COMPLETED,
            finished_at=timezone.now(),
        )
        with patch.object(arm_runner, "_jobs", {}):
            snap = arm_runner.get_latest_batch_run_snapshot(self.user.pk)
        self.assertEqual(snap["run_id"], latest.run_id)

        now_ts = 1000.0
        live = {
            "batch-run": {
                "run_id": "batch-run", "user_id": self.user.pk,
                "run_type": AIModelTestRun.RUN_TYPE_BATCH,
                "status": "running", "completed_pairs": 2, "total_pairs": 5,
                "current_task_name": "Task", "run_name": "Batch",
                "created_at_ts": 10.0, "updated_at_ts": 20.0,
            },
            "pd-run": {
                "run_id": "pd-run", "user_id": self.user.pk,
                "run_type": AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
                "status": "completed", "completed_pairs": 1, "total_pairs": 1,
                "current_task_name": "T", "run_name": "PD",
                "created_at_ts": 10.0, "updated_at_ts": 2000.0,
            },
            "single-run": {
                "run_id": "single-run", "user_id": self.user.pk,
                "run_type": "single", "status": "completed",
                "completed_models": 1, "total_models": 2,
                "current_model_title": "Model", "run_name": "Single",
                "created_at_ts": 10.0, "updated_at_ts": 2000.0,
            },
            "old-done": {
                "run_id": "old-done", "user_id": self.user.pk,
                "run_type": AIModelTestRun.RUN_TYPE_BATCH,
                "status": "completed", "updated_at_ts": 1.0,
            },
            "other-user": {
                "run_id": "other", "user_id": self.user.pk + 1,
                "status": "running",
            },
            "worker-live": {
                "run_id": "worker-live", "user_id": self.user.pk,
                "run_type": AIModelTestRun.RUN_TYPE_BATCH,
                "status": "running", "completed_pairs": 0, "total_pairs": 1,
                "current_task_name": "", "run_name": "W",
                "created_at_ts": 5.0, "updated_at_ts": 6.0,
            },
        }
        wrun = self._make_run(
            run_id="worker-live",
            status=AIModelTestRun.STATUS_RUNNING,
            executor=AIModelTestRun.EXECUTOR_WORKER,
            heartbeat_at=timezone.now(),
            progress_done=1, progress_total=3,
            current_task_name="WorkerTask", run_name="WorkerDB",
        )
        wrun2 = self._make_run(
            run_id="worker-db-only",
            status=AIModelTestRun.STATUS_PAUSED,
            executor=AIModelTestRun.EXECUTOR_WORKER,
            heartbeat_at=None,
            progress_done=0, progress_total=2,
            current_task_name="PausedTask", run_name="Paused",
        )
        with patch.object(arm_runner, "_jobs", live):
            runs = arm_runner.list_user_runs(self.user.pk, since_ts=now_ts)
        by_id = {r["run_id"]: r for r in runs}
        self.assertIn("batch-run", by_id)
        self.assertIn("pd-run", by_id)
        self.assertIn("single-run", by_id)
        self.assertNotIn("old-done", by_id)
        self.assertNotIn("other", by_id)
        self.assertIn("worker-live", by_id)
        self.assertEqual(by_id["worker-live"]["name"], "W")
        self.assertIn("worker-db-only", by_id)
        self.assertEqual(by_id["worker-db-only"]["current"], "PausedTask")
        self.assertEqual(by_id["batch-run"]["page_url"], "/ai/admin/arm/solve/")
        self.assertEqual(by_id["pd-run"]["page_url"], "/ai/admin/arm/prompt-debug/")
        self.assertEqual(by_id["single-run"]["page_url"], "")
        self.assertEqual(by_id["single-run"]["completed"], 1)
        self.assertEqual(by_id["single-run"]["total"], 2)
        self.assertEqual(by_id["single-run"]["current"], "Model")

    def test_finalize_batch_run_partial_and_errors(self):
        from ai.runners import arm_runner

        ctx = self._batch_ctx()
        run_id = ctx["run_id"]
        job = _make_job(run_id)
        job["results"] = [
            {"model_key": "M", "task_node_id": 1, "model_title": "Model",
             "status": "error", "verdict": "failed",
             "dl_error": "Ошибка компиляции\nподробно", "tokens": 5,
             "tokens_prompt": 2},
            {"model_key": "M", "task_node_id": 2, "model_title": "Model",
             "status": "ok", "verdict": "solved", "tokens": 3,
             "tokens_prompt": 1},
            {"model_key": "M", "task_node_id": 3, "_live": True,
             "result_id": None},
        ]
        job["model_progress"] = [
            {"model_key": "M1", "model_title": "Model1", "status": "error",
             "pair_errors": 2},
            {"model_key": "M2", "model_title": "", "status": "done"},
        ]
        job["log_lines"] = [{"ts": 1.0, "text": "log"}]
        with patch.object(arm_runner, "_jobs", {run_id: job}):
            with patch.object(arm_runner, "_is_cancel_requested", return_value=False):
                with patch.object(arm_runner, "_update_job") as upd:
                    arm_runner._finalize_batch_run(
                        ctx, record_stats=False, rerun=False, rerun_pairs=None,
                    )
        # _update_job замокан, поэтому проверяем сам in-memory job и БД.
        self.assertEqual(job["status"], "completed")
        self.assertEqual(len(job["results"]), 2)
        self.assertEqual(job["report"]["total_pairs"], 2)
        self.assertIn("log", [x["text"] for x in job["report"]["log_lines"]])
        ctx["log"].refresh_from_db()
        self.assertEqual(ctx["log"].status, AIRequestLog.STATUS_ERROR)
        self.assertIn("Решено 1 из 2", ctx["log"].error_message)
        self.assertIn("Модели, прерванные ошибкой цикла", ctx["log"].error_message)
        self.assertIn("Model1", ctx["log"].error_message)
        self.assertIn("Пары со сбоем обработки", ctx["log"].error_message)
        self.assertIn("2 — модели", ctx["log"].error_message)
        self.assertEqual(ctx["log"].tokens, 8)
        self.assertEqual(ctx["log"].tokens_prompt, 3)
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_COMPLETED)
        self.assertEqual(run.report["total_pairs"], 2)
        upd.assert_called_once_with(
            run_id, status="completed", cancelled=False,
        )

    def test_finalize_batch_run_evicted_and_cancelled(self):
        from ai.runners import arm_runner

        ctx = self._batch_ctx()
        run_id = ctx["run_id"]
        # Evicted: job отсутствует, строки в БД.
        AIModelTestResult.objects.create(
            run=ctx["test_run"], model_key="M", model_title="Model",
            task=self.task, status="ok", verdict="solved",
        )
        ctx["test_run"].report = {"log_lines": [{"ts": 1.0, "text": "saved"}]}
        ctx["test_run"].save(update_fields=["report"])
        with patch.object(arm_runner, "_jobs", {}):
            arm_runner._finalize_batch_run(
                ctx, record_stats=False, rerun=False, rerun_pairs=None,
            )
        ctx["log"].refresh_from_db()
        self.assertEqual(ctx["log"].status, AIRequestLog.STATUS_SUCCESS)
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.report["log_lines"][0]["text"], "saved")
        self.assertEqual(run.report["total_pairs"], 1)

        # Cancelled: job с cancelled + DB status cancelled; отчёт сохраняется
        # без перетирания статуса.
        ctx2 = self._batch_ctx()
        run_id2 = ctx2["run_id"]
        AIModelTestRun.objects.filter(pk=ctx2["test_run"].pk).update(
            status=AIModelTestRun.STATUS_CANCELLED,
        )
        job2 = _make_job(run_id2, cancelled=True)
        job2["results"] = [{"model_key": "M", "task_node_id": 1,
                            "model_title": "Model", "status": "ok",
                            "verdict": "solved"}]
        with patch.object(arm_runner, "_jobs", {run_id2: job2}):
            with patch.object(arm_runner, "_update_job") as upd:
                arm_runner._finalize_batch_run(
                    ctx2, record_stats=False, rerun=False, rerun_pairs=None,
                )
        self.assertEqual(job2["status"], "cancelled")
        ctx2["log"].refresh_from_db()
        self.assertIn("Прервано пользователем", ctx2["log"].error_message)
        run2 = AIModelTestRun.objects.get(run_id=run_id2)
        self.assertEqual(run2.status, AIModelTestRun.STATUS_CANCELLED)
        self.assertEqual(run2.report["total_pairs"], 1)
        upd.assert_called_once_with(
            run_id2, status="cancelled", cancelled=True,
        )

        # Rerun со статистикой: считаются только перезапущенные пары.
        ctx3 = self._batch_ctx()
        run_id3 = ctx3["run_id"]
        AIModelTestResult.objects.create(
            run=ctx3["test_run"], model_key="M", model_title="Model",
            task=self.task, status="ok", verdict="solved",
        )
        job3 = _make_job(run_id3)
        with patch.object(arm_runner, "_jobs", {run_id3: job3}):
            with patch.object(arm_runner, "_update_job"):
                with patch("ai.services.model_stats.record_batch_solve_stats") as stats:
                    arm_runner._finalize_batch_run(
                        ctx3, record_stats=True, rerun=True,
                        rerun_pairs={self.task.node_id: {"M"}},
                    )
        stats.assert_called_once()
        self.assertEqual(len(stats.call_args[0][0]), 1)
        self.assertEqual(job3["status"], "completed")
