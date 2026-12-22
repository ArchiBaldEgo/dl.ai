"""Coverage tests for remaining branches in ARM, console, lab and admin views.

New deterministic tests only; production code and existing tests are untouched.
"""

from __future__ import annotations

import json
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from ai.models import (
    AIRequestLog,
    AIModelTestResult,
    AIModelTestRun,
    AIDevTask,
    FindErrorCase,
    FindErrorCaseGroup,
    FindErrorCaseLabel,
    ProgrammingLanguage,
    Prompt,
    PromptLabResult,
    PromptLabRun,
    SharedPrompt,
    Task,
    Topic,
)
from ai.runners import arm_runner
from ai.runners import console_runner as console_runner
from ai.runners import prompt_lab_runner
from ai.services.task_registry import EXTENSION_TO_LANG

from .helpers import _AdminViewRequestMixin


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
    def _make_fixture(self):
        suffix = uuid.uuid4().hex[:8]
        self.user = get_user_model().objects.create_user(
            username=f"arm_cov_{suffix}", password="x",
        )
        self.lang = ProgrammingLanguage.objects.create(
            language_name=f"PascalCov_{suffix}",
        )
        self.topic = Topic.objects.create(
            topic_name_ru=f"ТемаCov_{suffix}", programming_language=self.lang,
        )
        self.task = Task.objects.create(
            node_id=950000 + int(uuid.uuid4().hex[:5], 16),
            task_id=850000 + int(uuid.uuid4().hex[:5], 16),
            name="TaskCov",
            statement="Сложите a и b",
            topic=self.topic,
            programming_language=self.lang,
            file_extension=".pas",
        )
        self.prompt = Prompt.objects.create(
            prompt_name_ru="ПромптCov",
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


class ArmCoverageTests(_BatchFixtureMixin, TestCase):
    PAS_CODE = "```pascal\nprogram p;\nbegin\nend.\n```"

    def setUp(self):
        self._make_fixture()

    # ---- helpers ---------------------------------------------------------

    def test_per_bucket_skips_none_key(self):
        rows = arm_runner._per_bucket(
            [
                {"model_key": None, "verdict": "solved", "tokens": 3, "duration": 1.0},
                {"model_key": "M", "verdict": "solved", "tokens": 2, "duration": 1.0},
            ],
            key_fn=lambda item: item.get("model_key"),
            label_fn=lambda item: item.get("model_key") or "?",
        )
        self.assertEqual([row["key"] for row in rows], ["M"])

    def test_carve_code_block_gap_split_trailing_span_and_too_short(self):
        gap = (
            "int a = 1;\nint b = 2;\n"
            "prose one here\nprose two here\nprose three here\n"
            "int c = 3;\nint d = 4;"
        )
        carved = arm_runner._carve_code_block(gap, ".c")
        self.assertIn("int a = 1;", carved)
        self.assertIn("int b = 2;", carved)
        self.assertNotIn("int c = 3;", carved)

        trailing = "int main() {\n  return 0;\n/* trailing */"
        carved_trailing = arm_runner._carve_code_block(trailing, ".c")
        self.assertIn("/* trailing */", carved_trailing)

        with patch.object(
            arm_runner, "_trim_prose_tail", return_value=["int a = 1;"],
        ):
            self.assertEqual(
                arm_runner._carve_code_block(
                    "int a = 1;\nint b = 2;", ".c",
                ),
                "",
            )

    def test_run_job_worker_outer_exception_updates_log_and_run(self):
        run_id = uuid.uuid4().hex
        job = _make_job(run_id)

        async def handler(message, client_id):
            return ("Ответ", 3)

        handlers = {"M": {"title": "Model", "handler": handler}}
        with patch.object(arm_runner, "_jobs", {run_id: job}), \
                patch.object(
                    arm_runner, "get_runtime_model_handlers",
                    return_value=handlers,
                ), \
                patch.object(
                    AIModelTestResult.objects, "update_or_create",
                    side_effect=RuntimeError("row boom"),
                ):
            arm_runner._run_job_worker(run_id, "вопрос", ["M"], self.user.pk)

        self.assertEqual(job["status"], "failed")
        self.assertIn("row boom", job["error_message"])
        run = AIModelTestRun.objects.get(run_id=run_id)
        self.assertEqual(run.status, AIModelTestRun.STATUS_FAILED)
        self.assertIn("row boom", run.error_message)
        log = AIRequestLog.objects.filter(
            user=self.user, source=AIRequestLog.SOURCE_ARM,
            mode=AIRequestLog.MODE_ARM,
        ).latest("pk")
        self.assertEqual(log.status, AIRequestLog.STATUS_ERROR)
        self.assertIn("row boom", log.error_message)

    # ---- prepare ---------------------------------------------------------

    def _prepare(self, run_id, *, task=None, **kwargs):
        defaults = {
            "ui_language": "Русский",
            "dl_test": True,
            "prompt_id": None,
            "course_id": None,
            "solve_file_extension": "",
            "solve_prog_lang_name": "",
            "programming_language_id": self.lang.pk,
            "programming_language_name": "Pascal",
            "prompt_name": "",
            "topic_id": None,
            "topic_name": "",
            "run_params": {},
            "rerun": False,
            "rerun_pairs": None,
            "start_time": timezone.now(),
            "use_solution_examples": False,
        }
        defaults.update(kwargs)
        state = {}
        job = _make_job(run_id)
        with patch.object(arm_runner, "_jobs", {run_id: job}), \
                patch(
                    "ai.services.task_registry.ensure_task",
                    return_value=task or self.task,
                ), \
                patch(
                    "ai.services.task_registry.dl_tree_path_map",
                    return_value={},
                ):
            ctx = arm_runner._prepare_batch_run(
                state, run_id, [(task or self.task).node_id], [self._model()],
                self.user.pk, "sid", **defaults,
            )
        return ctx, state, job

    def test_prepare_updates_existing_non_rerun_run(self):
        run = self._make_run(
            status=AIModelTestRun.STATUS_COMPLETED,
            finished_at=timezone.now(),
            error_message="old",
        )
        ctx, _, _ = self._prepare(run.run_id, task=self.task)
        self.assertIsNotNone(ctx)
        run.refresh_from_db()
        self.assertEqual(run.status, AIModelTestRun.STATUS_RUNNING)
        self.assertIsNone(run.finished_at)
        self.assertEqual(run.error_message, "")

    def test_prepare_falls_back_to_extension_language_name(self):
        task_nolang = Task.objects.create(
            node_id=self.task.node_id + 11,
            task_id=self.task.task_id + 11,
            name="NoLang",
            statement="Условие",
            topic=None,
            programming_language=None,
            file_extension=".pas",
        )
        ctx, _, _ = self._prepare(
            uuid.uuid4().hex,
            task=task_nolang,
            programming_language_id=None,
            programming_language_name="",
        )
        self.assertIsNotNone(ctx)
        expected = EXTENSION_TO_LANG.get(".pas", "")
        self.assertEqual(ctx["task_ctxs"][0]["prog_lang_name"], expected)
        self.assertTrue(expected)

    def test_prepare_prompt_name_cache_fallback_for_missing_prompt(self):
        missing_id = 99999999
        ctx, _, _ = self._prepare(
            uuid.uuid4().hex,
            prompt_id=missing_id,
        )
        self.assertIsNotNone(ctx)
        self.assertEqual(ctx["task_ctxs"][0]["prompt_id"], missing_id)
        self.assertIn(missing_id, ctx["prompt_name_cache"])
        self.assertEqual(ctx["prompt_name_cache"][missing_id], "")

    # ---- pair processing -------------------------------------------------

    def _run_pair(
        self,
        response,
        *,
        retry_handler=None,
        ctx=None,
        task_ctx=None,
        cancel=False,
        dl_result=None,
        acquire=True,
        save_solution=False,
        extract_side_effect=None,
        marker_return=None,
    ):
        ctx = ctx or self._batch_ctx()
        task_ctx = task_ctx or ctx["task_ctxs"][0]
        model = self._model(handler=retry_handler)
        patches = [
            patch.object(
                arm_runner, "_call_model_with_retries",
                return_value=(response, 0.1),
            ),
            patch.object(
                arm_runner, "_save_batch_task_solution",
                return_value=save_solution,
            ),
            patch(
                "ai.services.find_error_collector.collect_from_arm_result",
                lambda *a, **k: None,
            ),
        ]
        if isinstance(cancel, (list, tuple)):
            patches.append(patch.object(
                arm_runner, "_is_cancel_requested", side_effect=cancel,
            ))
        else:
            patches.append(patch.object(
                arm_runner, "_is_cancel_requested", return_value=cancel,
            ))
        if dl_result is not None:
            patches.append(patch.object(
                arm_runner, "_test_solution_on_dl", return_value=dl_result,
            ))
        if not acquire:
            patches.append(patch.object(
                arm_runner, "_acquire_dl_run_lock", return_value=False,
            ))
        if extract_side_effect is not None:
            patches.append(patch.object(
                arm_runner, "_extract_code_from_response",
                side_effect=extract_side_effect,
            ))
        if marker_return is not None:
            patches.append(patch.object(
                arm_runner, "has_language_marker",
                return_value=marker_return,
            ))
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

    def test_retry_cancel_returns_none(self):
        async def retry(message, client_id):
            return (self.PAS_CODE, 1, False)

        result, _, _, _ = self._run_pair(
            ("просто текст без кода", 5, False),
            retry_handler=retry,
            cancel=[False, True],
        )
        self.assertIsNone(result)
        self.assertFalse(AIModelTestResult.objects.exists())

    def test_retry_junk_gate_without_marker_clears_code(self):
        async def retry(message, client_id):
            return ("JUNKPROG", 0, False)

        ctx = self._batch_ctx()
        tc = dict(
            ctx["task_ctxs"][0],
            effective_ext=".mpc",
            prog_lang_name="C-MPA",
            solve_message="реши",
        )
        result, _, _, _ = self._run_pair(
            ("первый ответ без кода", 1, False),
            retry_handler=retry,
            ctx=ctx,
            task_ctx=tc,
            extract_side_effect=["", "JUNKPROG"],
            marker_return=False,
        )
        self.assertIsNotNone(result)
        self.assertEqual(result["failure_reason"], arm_runner._REASON_NO_CODE)
        self.assertIn("Не удалось извлечь код", result["dl_comment"])

    def test_dl_failure_reason_fallback_undefined(self):
        # Комментарий с success-маркером даёт пустую причину классификатора;
        # при verdict=failed ветка обязана подставить undefined.
        result, _, _, _ = self._run_pair(
            (self.PAS_CODE, 3, False),
            dl_result={
                "verdict": "failed", "comment": "Все тесты пройдены",
                "queue_id": 0,
            },
        )
        self.assertEqual(result["failure_reason"], arm_runner._REASON_UNDEFINED)

    def test_non_numeric_task_prompt_id_becomes_none(self):
        ctx = self._batch_ctx(dl_test=False)
        tc = dict(ctx["task_ctxs"][0], prompt_id="bad-int")
        result, _, _, _ = self._run_pair(
            (self.PAS_CODE, 3, False),
            ctx=ctx,
            task_ctx=tc,
            extract_side_effect=["program p;\nbegin\nend."],
        )
        self.assertIsNotNone(result)
        self.assertIsNone(result["prompt_id"])
        self.assertEqual(result["prompt_name"], "")
        row = AIModelTestResult.objects.get(pk=result["result_id"])
        self.assertIsNone(row.prompt_id)
        self.assertEqual(row.prompt_name, "")

    def test_write_lock_failure_returns_none_without_row(self):
        ctx = self._batch_ctx(dl_test=False)
        result, _, _, _ = self._run_pair(
            (self.PAS_CODE, 3, False),
            ctx=ctx,
            acquire=False,
            extract_side_effect=["program p;\nbegin\nend."],
        )
        self.assertIsNone(result)
        self.assertFalse(AIModelTestResult.objects.exists())

    # ---- prompt debug ----------------------------------------------------

    def _pd_ctx(self, **overrides):
        run = overrides.pop("run", None) or self._make_run(
            run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
        )
        ctx = self._batch_ctx(
            run=run,
            run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
            prompt_attempts=3,
            prompt_debug_payloads={},
            prompt_debug_skipped=set(),
        )
        ctx["task_ctxs"][0]["prompt_id"] = self.prompt.pk
        ctx.update(overrides)
        return ctx

    def _pd_job(self, run_id, model_index=0, status="done"):
        return _make_job(
            run_id,
            model_progress=[{
                "model_key": "M", "model_title": "Model",
                "status": status, "current_task_node_id": "",
                "current_task_name": "",
            }],
        )

    def test_mark_verification_started_missing_job_and_progress_entry(self):
        with patch.object(arm_runner, "_jobs", {}):
            arm_runner._mark_prompt_debug_verification_started("missing", 0)

        job = _make_job("no-entry", model_progress=[])
        with patch.object(arm_runner, "_jobs", {"no-entry": job}):
            arm_runner._mark_prompt_debug_verification_started("no-entry", 0)
        self.assertTrue(job["verification_started"])

        job2 = self._pd_job("with-entry")
        with patch.object(arm_runner, "_jobs", {"with-entry": job2}):
            arm_runner._mark_prompt_debug_verification_started("with-entry", 0)
        self.assertEqual(job2["model_progress"][0]["status"], "running")
        self.assertTrue(job2["verification_started"])

    def test_verification_loop_stops_on_cancel(self):
        ctx = self._pd_ctx()
        job = self._pd_job(ctx["run_id"])
        with patch.object(arm_runner, "_jobs", {ctx["run_id"]: job}), \
                patch.object(
                    arm_runner, "_is_cancel_requested", return_value=True,
                ), \
                patch.object(arm_runner, "_wait_resume", return_value=True), \
                patch.object(arm_runner, "_process_batch_pair") as proc:
            arm_runner._run_prompt_debug_verification_loop(
                ctx, self._model(), 0, threading.Lock(),
            )
        proc.assert_not_called()

    def test_verification_loop_stops_when_wait_resume_false(self):
        ctx = self._pd_ctx()
        job = self._pd_job(ctx["run_id"])
        with patch.object(arm_runner, "_jobs", {ctx["run_id"]: job}), \
                patch.object(
                    arm_runner, "_is_cancel_requested", return_value=False,
                ), \
                patch.object(arm_runner, "_wait_resume", return_value=False), \
                patch.object(arm_runner, "_process_batch_pair") as proc:
            arm_runner._run_prompt_debug_verification_loop(
                ctx, self._model(), 0, threading.Lock(),
            )
        proc.assert_not_called()

    def test_verification_loop_breaks_after_none_item(self):
        ctx = self._pd_ctx()
        job = self._pd_job(ctx["run_id"])
        with patch.object(arm_runner, "_jobs", {ctx["run_id"]: job}), \
                patch.object(
                    arm_runner, "_is_cancel_requested", return_value=False,
                ), \
                patch.object(arm_runner, "_wait_resume", return_value=True), \
                patch.object(
                    arm_runner, "_process_batch_pair", return_value=None,
                ) as proc:
            arm_runner._run_prompt_debug_verification_loop(
                ctx, self._model(), 0, threading.Lock(),
            )
        proc.assert_called_once()
        self.assertEqual(job["model_progress"][0]["status"], "done")

    def test_prompt_debug_stats_light_state_and_regressed(self):
        base = {
            "task_node_id": self.task.node_id,
            "task_name": self.task.name,
            "model_key": "M",
            "model_title": "Model",
            "topic_name": "Тема",
            "prompt_name": "Промпт",
        }
        results = [
            {**base, "prompt_debug_state": {}},
            {**base, "prompt_debug_state": {
                "committed": True, "fixed": True, "skipped": True,
                "attempts": 2, "verification": "failed",
                "last_verdict": "solved",
            }},
            {**base, "prompt_debug_state": {"verification": "solved"}},
            {**base, "prompt_debug_state": {
                "committed": True, "last_verdict": "failed",
            }},
        ]
        stats = arm_runner._prompt_debug_report_stats(results)
        self.assertEqual(stats["prompts_updated"], 0)
        self.assertEqual(stats["committed_pairs"], 2)
        self.assertEqual(stats["fixed"], 1)
        self.assertEqual(stats["skipped_pairs"], 1)
        self.assertEqual(stats["verification"], {
            "checked": 2, "solved": 1, "failed": 1, "regressed": 1,
        })

    def test_attach_prompt_debug_report_falsy_and_regressed_hint(self):
        self.assertIsNone(arm_runner._attach_prompt_debug_report(None, []))
        empty = {}
        self.assertEqual(
            arm_runner._attach_prompt_debug_report(empty, []), {},
        )

        report = {"hints": []}
        out = arm_runner._attach_prompt_debug_report(
            report,
            [],
            stats={
                "prompts_updated": 0,
                "committed_pairs": 0,
                "fixed": 0,
                "fixed_by_topic": [],
                "skipped_pairs": 0,
                "verification": {
                    "checked": 1, "solved": 0, "failed": 1, "regressed": 1,
                },
            },
        )
        self.assertTrue(any(
            "Перестали решаться после проверки: 1." in hint
            for hint in out["hints"]
        ))

    def test_close_stale_connections_swallows_exception(self):
        with patch.object(
            connection, "get_autocommit", side_effect=RuntimeError("boom"),
        ):
            arm_runner._close_stale_connections_if_safe()

    def test_finalize_evicted_prompt_debug_attaches_report(self):
        run = self._make_run(run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG)
        ctx = self._batch_ctx(
            run=run, run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
        )
        payload = {
            "prompt_id": self.prompt.pk,
            "prompt_name": "ПромптCov",
            "max_attempts": 2,
            "attempts": [
                {"verdict": "failed"},
                {"verdict": "solved"},
            ],
            "committed": True,
            "commit_error": "",
            "usage": {"duration": 0.1, "tokens": 2, "prompt_tokens": 3},
            "verification": {"verdict": "solved"},
            "skipped": False,
            "skip_reason": "",
            "stopped": "",
            "stopped_by_user": False,
            "note": "",
        }
        AIModelTestResult.objects.create(
            run=run,
            model_key="M",
            model_title="Model",
            task=self.task,
            status="ok",
            verdict="solved",
            prompt_debug=payload,
        )
        with patch.object(arm_runner, "_jobs", {}):
            arm_runner._finalize_batch_run(
                ctx, record_stats=False, rerun=False, rerun_pairs=None,
            )
        run.refresh_from_db()
        report = run.report or {}
        self.assertIn("prompt_debug", report)
        self.assertEqual(report["prompt_debug"]["fixed"], 1)
        self.assertEqual(report["prompt_debug"]["prompts_updated"], 1)
        self.assertEqual(
            report["prompt_debug"]["verification"]["solved"], 1,
        )

    # ---- start/rerun -----------------------------------------------------

    def test_start_batch_solve_empty_model_keys_uses_handlers(self):
        handlers = {"Web_M1": {"title": "M", "handler": object()}}
        with patch.object(
            arm_runner, "get_runtime_model_handlers", return_value=handlers,
        ), patch.object(arm_runner, "is_arm_solve_model", return_value=True):
            run_id, err = arm_runner.start_batch_solve_run(
                [], [], self.user.pk, "sid",
            )
        self.assertIsNone(run_id)
        self.assertIn("Не выбрано ни одной задачи", err)

    def test_rerun_pairs_with_no_matching_node_ids_returns_error(self):
        run = self._make_run(status=AIModelTestRun.STATUS_COMPLETED)
        handlers = {"Web_M1": {"title": "M", "handler": object()}}
        with patch.object(
            arm_runner, "collect_unsolved_pairs",
            return_value=([], {self.task.node_id: {"Web_M1"}}),
        ), patch.object(
            arm_runner, "get_runtime_model_handlers", return_value=handlers,
        ), patch.object(
            arm_runner, "is_arm_solve_model", return_value=True,
        ), patch.object(arm_runner, "_jobs", {}):
            out = arm_runner.start_batch_rerun_pairs(
                run.run_id, self.user.pk, "sid",
            )
        self.assertIsNone(out[0])
        self.assertIn("Нет перезапускаемых пар", out[1])
        self.assertEqual(out[2], [])


class ConsoleCoverageTests(SimpleTestCase):
    def setUp(self):
        with console_runner._jobs_lock:
            self._saved_jobs = dict(console_runner._jobs)
            console_runner._jobs.clear()

    def tearDown(self):
        with console_runner._jobs_lock:
            console_runner._jobs.clear()
            console_runner._jobs.update(self._saved_jobs)

    def _seed_job(self, run_id="r1"):
        with console_runner._jobs_lock:
            console_runner._jobs[run_id] = {
                "run_id": run_id, "user_id": 7, "status": "running",
                "error_message": "", "total": None, "completed": 0,
                "current": "", "results": [], "summary": None, "log": [],
                "created_at_ts": time.time(), "updated_at_ts": time.time(),
            }

    def test_parser_skips_dash_in_header_and_final_fail_flushes_current(self):
        events = list(console_runner._parse_test_output(
            ["=" * 43, "-" * 43, "plain"],
        ))
        self.assertEqual(events, [("log", "plain")])

        lines = [
            "=" * 43,
            "FAIL: test_x (ai.tests.ChatTests)",
            "-" * 43,
            "Traceback line",
            "FAILED (failures=1, errors=2)",
        ]
        events = list(console_runner._parse_test_output(lines))
        self.assertEqual([kind for kind, _ in events], ["traceback", "final"])
        self.assertEqual(events[0][1]["method"], "test_x")
        self.assertIn("Traceback line", events[0][1]["traceback"])
        self.assertEqual(events[1][1], {
            "ok": False, "failures": 1, "errors": 2, "skipped": 0,
            "expected_failures": 0, "unexpected_successes": 0,
        })

    def test_log_dir_default_base_dir(self):
        with tempfile.TemporaryDirectory() as tmp, \
                override_settings(BASE_DIR=tmp):
            path = console_runner._log_dir()
            expected = Path(tmp, *console_runner._LOG_DIR_NAME.split("/"))
            self.assertEqual(path, expected)
            self.assertTrue(path.is_dir())

    def test_rotate_logs_swallows_unlink_oserror(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(12):
                name = f"test_console_202601{i:02d}_000000_{i:08x}.log"
                (root / name).write_text("x")
            with patch.object(Path, "unlink", side_effect=OSError("busy")):
                console_runner._rotate_logs(root)
            self.assertEqual(
                len(list(root.glob("test_console_*.log"))), 12,
            )

    def test_list_disk_logs_errors_return_empty_or_zero_size(self):
        with patch.object(
            console_runner, "_log_dir", side_effect=OSError("denied"),
        ):
            self.assertEqual(console_runner.list_disk_logs(), [])

        class BadDir:
            def iterdir(self):
                raise OSError("denied")

        with patch.object(console_runner, "_log_dir", return_value=BadDir()):
            self.assertEqual(console_runner.list_disk_logs(), [])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            name = "test_console_20260101_000000_abcdef01.log"
            (root / name).write_text("plain\n", encoding="utf-8")
            with patch.object(
                console_runner, "_log_dir", return_value=root,
            ), patch.object(
                Path, "stat", side_effect=OSError("stat denied"),
            ):
                entries = console_runner.list_disk_logs(root)
            self.assertEqual(len(entries), 1)
            self.assertEqual(entries[0]["size_bytes"], 0)

    def test_read_disk_log_log_dir_error_returns_none(self):
        with patch.object(
            console_runner, "_log_dir", side_effect=OSError("denied"),
        ):
            self.assertIsNone(console_runner.read_disk_log(
                "test_console_20260101_000000_abcdef01.log",
            ))

    def test_run_worker_traceback_logged(self):
        self._seed_job()

        class FakeProc:
            stdout = [
                "=" * 43 + "\n",
                "ERROR: test_bad (ai.tests.ChatTests)\n",
                "-" * 43 + "\n",
                "ValueError: boom\n",
                "=" * 43 + "\n",
                "Ran 1 test in 0.01s\n",
                "OK (skipped=0)\n",
            ]

            def wait(self):
                return 0

        with patch(
            "ai.runners.console_runner._count_test_cases", return_value=0,
        ), patch(
            "ai.runners.console_runner.subprocess.Popen",
            return_value=FakeProc(),
        ), patch(
            "ai.runners.console_runner._log_dir", side_effect=OSError("ro"),
        ), patch(
            "ai.runners.console_runner.open", side_effect=OSError("ro"),
            create=True,
        ):
            console_runner._run_worker("r1")
        with console_runner._jobs_lock:
            job = console_runner._jobs["r1"]
        texts = [entry["text"] for entry in job["log"]]
        self.assertTrue(any("Подробности ошибки" in t for t in texts))
        self.assertTrue(any("ValueError: boom" in t for t in texts))

    def test_run_worker_final_fail_logged(self):
        self._seed_job()

        class FakeProc:
            stdout = [
                "test_fail (ai.tests.ChatTests) ... FAIL\n",
                "Ran 1 test in 0.01s\n",
                "FAILED (failures=1)\n",
            ]

            def wait(self):
                return 0

        with patch(
            "ai.runners.console_runner._count_test_cases", return_value=0,
        ), patch(
            "ai.runners.console_runner.subprocess.Popen",
            return_value=FakeProc(),
        ), patch(
            "ai.runners.console_runner._log_dir", side_effect=OSError("ro"),
        ), patch(
            "ai.runners.console_runner.open", side_effect=OSError("ro"),
            create=True,
        ):
            console_runner._run_worker("r1")
        with console_runner._jobs_lock:
            job = console_runner._jobs["r1"]
        texts = [entry["text"] for entry in job["log"]]
        self.assertTrue(any("❌ ИТОГ" in t for t in texts))
        self.assertIsNotNone(job["summary"])

    def test_run_worker_footer_and_close_oserror_swallowed(self):
        self._seed_job()

        class FakeProc:
            stdout = [
                "test_ok (ai.tests.ChatTests) ... ok\n",
                "Ran 1 test in 0.01s\n",
                "OK (skipped=0)\n",
            ]

            def wait(self):
                return 0

        class FooterFailLog:
            def __init__(self):
                self.closes = 0
                self.writes = []

            def write(self, text):
                if "=== END" in text:
                    raise OSError("footer write denied")
                self.writes.append(text)

            def flush(self):
                pass

            def close(self):
                self.closes += 1
                raise OSError("close denied")

        handle = FooterFailLog()
        open_mock = patch(
            "ai.runners.console_runner.open", return_value=handle,
            create=True,
        )
        with tempfile.TemporaryDirectory() as tmp, \
                patch(
                    "ai.runners.console_runner._count_test_cases",
                    return_value=1,
                ), \
                patch(
                    "ai.runners.console_runner.subprocess.Popen",
                    return_value=FakeProc(),
                ), \
                patch(
                    "ai.runners.console_runner._log_dir",
                    return_value=Path(tmp),
                ), \
                open_mock as mocked_open:
            console_runner._run_worker("r1")
        mocked_open.assert_called_once()
        self.assertEqual(handle.closes, 1)
        self.assertTrue(any("=== RUN" in chunk for chunk in handle.writes))
        with console_runner._jobs_lock:
            job = console_runner._jobs["r1"]
        self.assertEqual(job["status"], "completed")

    def test_get_test_run_snapshot_deepcopies(self):
        with console_runner._jobs_lock:
            console_runner._jobs["r1"] = {
                "run_id": "r1", "status": "running",
                "nested": {"values": [1]},
            }
        snap = console_runner.get_test_run_snapshot("r1")
        self.assertIsNotNone(snap)
        self.assertIsNot(snap, console_runner._jobs["r1"])
        snap["nested"]["values"].append(2)
        self.assertEqual(console_runner._jobs["r1"]["nested"]["values"], [1])


class _PromptLabFixtureMixin:
    def _make_fixture(self):
        suffix = uuid.uuid4().hex[:8]
        self.user = get_user_model().objects.create_user(
            username=f"lab_cov_{suffix}", password="x", is_staff=True,
        )
        self.lang = ProgrammingLanguage.objects.create(
            language_name=f"C-MPA-{suffix}",
        )
        self.group = FindErrorCaseGroup.objects.create(
            dataset="lab-cov", name="Задача",
            source_ref=f"lab-cov/{uuid.uuid4().hex}",
            programming_language=self.lang, topic_name="Тема",
            statement="Условие задачи", file_extension=".mpc",
            dl_node_id=123, dl_course_id=1450, dl_task_id=456,
        )
        self.case = FindErrorCase.objects.create(
            group=self.group, name="1",
            source_ref=f"lab-cov/{uuid.uuid4().hex}/1",
            code="int a;\nvoid main() {}\n", labels_status="known",
            baseline_status="failed",
        )
        FindErrorCaseLabel.objects.create(case=self.case, code=3, text="init")

    def _make_run(self, **overrides):
        values = {
            "run_id": uuid.uuid4().hex,
            "status": PromptLabRun.STATUS_RUNNING,
            "user": self.user,
            "case_count": 1,
            "case_ids": [self.case.pk],
            "model_keys": ["Ollama_test"],
            "model_titles": ["Test"],
            "pipeline": PromptLabRun.PIPELINE_DETECT,
            "fixer_mode": PromptLabRun.FIXER_SAME,
            "max_repair_attempts": 1,
        }
        values.update(overrides)
        return PromptLabRun.objects.create(**values)

    def _model(self, handler, key="Ollama_test", title="Test"):
        return {"key": key, "title": title, "handler": handler}


class PromptLabCoverageTests(_PromptLabFixtureMixin, TestCase):
    def setUp(self):
        self._make_fixture()

    def test_resolve_models_skips_handler_missing_entry(self):
        handlers = {
            "Ollama_ok": {"title": "OK", "handler": object()},
        }
        with patch(
            "ai.runners.prompt_lab_runner.get_runtime_model_handlers",
            return_value=handlers,
        ), patch(
            "ai.runners.prompt_lab_runner.is_arm_solve_model",
            return_value=True,
        ):
            models = prompt_lab_runner._resolve_models(["Missing", "Ollama_ok"])
        self.assertEqual([m["key"] for m in models], ["Ollama_ok"])

    def test_resolve_prompt_returns_find_error_prompt(self):
        prompt = Prompt.objects.create(
            prompt_name_ru="FindErrPrompt",
            prompt_text_ru="Найди ошибку",
            mode=Prompt.MODE_FIND_ERROR,
        )
        base = SharedPrompt.objects.filter(mode="find_error").first()
        base_text = (base.prompt_text_ru if base is not None else "") or ""
        resolved = prompt_lab_runner._resolve_prompt(prompt.pk)
        self.assertEqual(resolved, (
            prompt, str(prompt), prompt.prompt_text_ru, base_text, prompt.pk,
        ))

    def test_run_dl_stage_retry_history_reset_exception_is_swallowed(self):
        run = self._make_run(
            pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR_TEST,
            max_repair_attempts=2,
        )
        failed = {
            "verdict": "failed", "comment": "Wrong answer [test1]",
            "submit_error": "", "queue_id": 7,
        }
        solved = {
            "verdict": "solved", "comment": "Все тесты пройдены",
            "submit_error": "", "queue_id": 8,
        }
        test_data = [{
            "test_number": 1, "input": "1 2", "expected_output": "3",
        }]

        async def fixer_handler(message, client_id):
            return ("```cmpa\nint c;\nvoid main() {}\n```", 5, False, False, 10)

        fixer_model = self._model(fixer_handler, key="FixerM", title="Fixer")
        reset_mock = patch.object(
            prompt_lab_runner._HISTORY, "reset",
            side_effect=RuntimeError("cache down"),
        )
        with patch(
            "ai.runners.prompt_lab_runner._test_solution_on_dl",
            side_effect=[failed, solved],
        ), patch(
            "ai.runners.prompt_lab_runner.fetch_failed_test_data",
            return_value=test_data,
        ), reset_mock as reset:
            fields = prompt_lab_runner._run_dl_stage(
                run=run, run_id=run.run_id, case=self.case,
                session_id="SID", parsed=[3],
                labels=list(self.case.labels.all()), labels_known=True,
                fixer_model=fixer_model,
                detector_raw="Разбор.\nКОДЫ: 3",
                fixed_code="int b;\nvoid main() {}",
            )
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_PASSED)
        self.assertEqual(fields["dl_attempts"], 2)
        reset.assert_called_once()


class _AdminArmCoverageBase(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        suffix = uuid.uuid4().hex[:8]
        user_model = get_user_model()
        self.su = user_model.objects.create_superuser(
            username=f"arm_cov_su_{suffix}", password="x",
            email="cov@example.com",
        )
        self.staff = user_model.objects.create_user(
            username=f"arm_cov_staff_{suffix}", password="x", is_staff=True,
        )
        self.plain = user_model.objects.create_user(
            username=f"arm_cov_plain_{suffix}", password="x",
        )
        self.lang = ProgrammingLanguage.objects.create(
            language_name="Pascal",
        )
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang,
        )


class AdminArmCoverageTests(_AdminArmCoverageBase):
    def _start(self, payload):
        from ai.admin.arm import admin_arm_solve_start_view

        request = self._admin_request(
            self.su, method="post", path="/ai/admin/arm/solve/start/",
            data=json.dumps(payload), content_type="application/json",
        )
        with patch(
            "ai.admin.arm._resolve_session_id", return_value="sid",
        ), patch(
            "ai.admin.arm._resolve_active_course_id",
            return_value=(1450, ""),
        ), patch(
            "ai.admin.arm._fetch_delta_options", return_value=[],
        ), patch(
            "ai.admin.arm.start_batch_solve_run",
            return_value=("run-1", None),
        ) as start_mock, patch(
            "ai.admin.arm.get_arm_run_snapshot",
            return_value={"run_id": "run-1"},
        ):
            response = admin_arm_solve_start_view(request)
        return response, start_mock

    def _payload(self, **extra):
        payload = {
            "node_ids": [101, 102], "models": ["FakeModel"],
            "language_id": self.lang.id,
            "arm_topic_id": self.topic.id,
        }
        payload.update(extra)
        return payload

    def test_parse_task_status_payload_non_dict_json(self):
        from ai.admin.arm import _parse_task_status_payload

        request = self.factory.post(
            "/x/", data=json.dumps([]), content_type="application/json",
        )
        payload, error = _parse_task_status_payload(request, max_nodes=10)
        self.assertIsNone(payload)
        self.assertEqual(error.status_code, 400)
        self.assertEqual(
            json.loads(error.content)["message"],
            "Некорректные course_id, language_id или node_ids",
        )

    def test_refresh_view_returns_parse_error(self):
        from ai.admin.arm import admin_arm_solve_refresh_task_statuses_view

        request = self._admin_request(
            self.staff, method="post",
            path="/ai/admin/arm/solve/refresh-task-statuses/",
            data=json.dumps([]), content_type="application/json",
        )
        response = admin_arm_solve_refresh_task_statuses_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["message"],
            "Некорректные course_id, language_id или node_ids",
        )

    def test_start_invalid_language_id_falls_back_to_extension(self):
        response, start = self._start(
            self._payload(language_id="abc", file_extension=".pas"),
        )
        self.assertEqual(response.status_code, 200)
        start.assert_called_once()
        self.assertEqual(start.call_args.kwargs["solve_file_extension"], ".pas")

    def test_start_invalid_topic_id_becomes_none(self):
        response, start = self._start(
            self._payload(arm_topic_id="not-a-number"),
        )
        self.assertEqual(response.status_code, 200)
        start.assert_called_once()
        self.assertIsNone(start.call_args.kwargs["topic_id"])
        self.assertEqual(start.call_args.kwargs["topic_name"], "")

    def test_start_invalid_prompt_id_becomes_none(self):
        response, start = self._start(
            self._payload(prompt_id="not-a-number"),
        )
        self.assertEqual(response.status_code, 200)
        start.assert_called_once()
        self.assertIsNone(start.call_args.kwargs["prompt_id"])
        self.assertEqual(start.call_args.kwargs["prompt_name"], "")

    def test_resume_requires_run_id_and_returns_404_when_missing(self):
        from ai.admin.arm import admin_arm_solve_resume_view

        path = "/ai/admin/arm/solve/resume/"
        request = self._admin_request(
            self.staff, method="post", path=path,
            data=json.dumps({}), content_type="application/json",
        )
        response = admin_arm_solve_resume_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["message"], "run_id is required",
        )

        request = self._admin_request(
            self.staff, method="post", path=path,
            data=json.dumps({"run_id": "r1"}),
            content_type="application/json",
        )
        with patch("ai.admin.arm.resume_arm_run", return_value=False):
            response = admin_arm_solve_resume_view(request)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            json.loads(response.content)["message"],
            "Процесс не найден или уже завершен",
        )

    def _make_result(self, ext):
        task = Task.objects.create(
            node_id=955001, task_id=855001, name="TaskDl",
            statement="S", file_extension=".pas",
        )
        run = AIModelTestRun.objects.create(
            run_id=uuid.uuid4().hex,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            user=self.su,
            status=AIModelTestRun.STATUS_COMPLETED,
        )
        return AIModelTestResult.objects.create(
            run=run, task=task, model_key="ModelKey", model_title="Model Title",
            status="ok", verdict="solved", code="program p;",
            file_extension_snapshot=ext,
        )

    def test_download_adds_dot_to_extension(self):
        from ai.admin.arm import admin_arm_solve_result_download_view

        result = self._make_result("pas")
        request = self._admin_request(
            self.su,
            path=f"/ai/admin/arm/solve/result/{result.pk}/download/",
        )
        response = admin_arm_solve_result_download_view(request, result.pk)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(
            response["Content-Disposition"].endswith('.pas"'),
        )

    def test_download_adds_dot_after_sanitizing_extension(self):
        from ai.admin.arm import admin_arm_solve_result_download_view

        result = self._make_result("pas")
        real_sub = re.sub
        calls = {"n": 0}

        def fake_sub(pattern, repl, string, *args, **kwargs):
            if string == ".pas" and calls["n"] == 0:
                calls["n"] += 1
                return "pas"
            return real_sub(pattern, repl, string, *args, **kwargs)

        request = self._admin_request(
            self.su,
            path=f"/ai/admin/arm/solve/result/{result.pk}/download/",
        )
        with patch("ai.admin.arm.re.sub", side_effect=fake_sub):
            response = admin_arm_solve_result_download_view(
                request, result.pk,
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls["n"], 1)
        self.assertTrue(
            response["Content-Disposition"].endswith('.pas"'),
        )


class AdminTasksCoverageTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        suffix = uuid.uuid4().hex[:8]
        self.dev = get_user_model().objects.create_user(
            username=f"tasks_cov_dev_{suffix}", password="x",
        )

    def test_edit_empty_body_sets_payload_empty(self):
        from ai.admin.tasks import admin_task_edit_view

        task = AIDevTask.objects.create(
            title="Исходный", kind="front", priority_no=1,
            created_by=self.dev,
        )
        request = self.factory.post(
            f"/ai/admin/tasks/{task.pk}/edit/",
            data=b"", content_type="application/json",
        )
        request.user = self.dev
        self.assertEqual(request.body, b"")
        response = admin_task_edit_view(request, task.pk)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["message"],
            "Название таска обязательно",
        )
