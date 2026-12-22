"""Additional branch-coverage tests for:
ai/management/commands/run_arm_worker.py
ai/management/commands/run_prompt_lab_worker.py
"""

from __future__ import annotations

import io
import threading
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.test import TestCase

from ai.management.commands import run_arm_worker as arm_worker
from ai.management.commands import run_prompt_lab_worker as lab_worker
from ai.models import AIModelTestRun, PromptLabRun
from ai.runners import arm_runner


class RunArmWorkerUnitTests(TestCase):
    def setUp(self):
        self.cmd = arm_worker.Command(stdout=io.StringIO())

    def test_ordered_models_filters_and_preserves_order(self):
        handlers = {
            "Web_A": {"title": "Web A", "handler": "hA"},
            "Ollama_B": {"title": "Ollama B", "handler": "hB"},
            "Groq_C": {"title": "Groq C", "handler": "hC"},
        }
        with patch(
            "ai.services.model_health.get_runtime_model_handlers",
            return_value=handlers,
        ):
            models = self.cmd._ordered_models([
                None, "", "  ", "Missing", "Groq_C", "Ollama_B", " Web_A ",
            ])
            empty = self.cmd._ordered_models(None)
        self.assertEqual(empty, [])
        self.assertEqual(models, [
            {"key": "Ollama_B", "title": "Ollama B", "handler": "hB"},
            {"key": "Web_A", "title": "Web A", "handler": "hA"},
        ])

    def test_execute_no_models_marks_run_failed(self):
        run = AIModelTestRun.objects.create(run_id="arm-no-models")
        payload = {"run_id": run.run_id, "model_keys": ["Invalid"]}
        with patch(
            "ai.services.model_health.get_runtime_model_handlers",
            return_value={"Invalid": {"title": "X", "handler": "h"}},
        ), patch.object(arm_runner, "_run_batch_job_worker") as worker:
            self.cmd._execute(payload)
        run.refresh_from_db()
        self.assertEqual(run.status, AIModelTestRun.STATUS_FAILED)
        self.assertEqual(run.error_message, "Нет доступных моделей для solve.")
        worker.assert_not_called()

    def test_execute_success_passes_payload_and_cleans_job(self):
        handlers = {"Web_A": {"title": "Web A", "handler": "hA"}}
        job = {
            "run_id": "arm-run-1", "total_pairs": 6,
            "status": "running",
        }
        fake_jobs = {}
        lock = threading.Lock()
        payload = {
            "run_id": "arm-run-1",
            "user_id": 7,
            "node_ids": ["n1", "n2", "n3"],
            "model_keys": ["Web_A"],
            "run_type": None,
            "prompt_attempts": None,
            "run_name": "",
            "topic_id": None,
            "topic_name": "",
            "run_params": None,
            "session_id": None,
            "extra_flag": True,
        }
        with patch(
            "ai.services.model_health.get_runtime_model_handlers",
            return_value=handlers,
        ), patch.object(arm_runner, "_jobs", fake_jobs), \
                patch.object(arm_runner, "_jobs_lock", lock), \
                patch.object(arm_runner, "_make_batch_job", return_value=job) as make, \
                patch.object(arm_runner, "_update_job") as update, \
                patch.object(arm_runner, "_run_batch_job_worker") as worker, \
                patch.object(arm_worker.time, "time", return_value=123.5):
            self.cmd._execute(payload)
        make.assert_called_once_with(
            run_id="arm-run-1",
            user_id=7,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            prompt_attempts=0,
            ordered_models=[{"key": "Web_A", "title": "Web A", "handler": "hA"}],
            total_pairs=3,
            run_name="",
            topic_id=None,
            topic_name="",
            run_params={},
            now_ts=123.5,
            executor=AIModelTestRun.EXECUTOR_WORKER,
        )
        update.assert_called_once_with(
            "arm-run-1",
            total_pairs=6,
            current_model_key="Web_A",
            current_model_title="Web A",
        )
        worker.assert_called_once_with(
            "arm-run-1",
            ["n1", "n2", "n3"],
            [{"key": "Web_A", "title": "Web A", "handler": "hA"}],
            7,
            "",
            prompt_attempts=None,
            run_type=None,
            run_name="",
            topic_id=None,
            topic_name="",
            run_params=None,
            extra_flag=True,
        )
        self.assertEqual(fake_jobs, {})

    def test_execute_removes_job_on_worker_exception(self):
        handlers = {"Web_A": {"title": "Web A", "handler": "hA"}}
        fake_jobs = {}
        lock = threading.Lock()
        job = {"run_id": "arm-fail", "total_pairs": 1}
        payload = {"run_id": "arm-fail", "node_ids": [1], "model_keys": ["Web_A"]}
        with patch(
            "ai.services.model_health.get_runtime_model_handlers",
            return_value=handlers,
        ), patch.object(arm_runner, "_jobs", fake_jobs), \
                patch.object(arm_runner, "_jobs_lock", lock), \
                patch.object(arm_runner, "_make_batch_job", return_value=job), \
                patch.object(arm_runner, "_update_job"), \
                patch.object(
                    arm_runner, "_run_batch_job_worker",
                    side_effect=RuntimeError("boom"),
                ):
            with self.assertRaises(RuntimeError):
                self.cmd._execute(payload)
        self.assertEqual(fake_jobs, {})


class RunArmWorkerHandleTests(TestCase):
    def setUp(self):
        self.out = io.StringIO()

    def _patches(self, **overrides):
        values = {
            "requeue_processing": 0,
            "reap_lost_worker_runs": 0,
            "reserve": None,
            "mark_worker_alive": MagicMock(),
            "ack": MagicMock(),
        }
        values.update(overrides)
        stack = [
            patch.object(arm_worker.signal, "signal"),
            patch.object(arm_worker.threading, "Thread"),
            patch.object(arm_worker, "mark_worker_alive", values["mark_worker_alive"]),
            patch.object(arm_worker, "requeue_processing", return_value=values["requeue_processing"]),
            patch.object(arm_worker, "reserve", return_value=values["reserve"]),
            patch.object(arm_worker, "ack", values["ack"]),
            patch.object(arm_worker, "close_old_connections"),
            patch.object(
                arm_runner, "reap_lost_worker_runs",
                return_value=values["reap_lost_worker_runs"],
            ),
        ]
        mocks = []
        for patcher in stack:
            mocks.append(patcher.start())
            self.addCleanup(patcher.stop)
        return mocks[1]

    def test_once_empty_queue_and_warnings(self):
        thread_cls = self._patches(requeue_processing=2, reap_lost_worker_runs=3)
        with patch.object(arm_worker.logger, "warning") as warning:
            call_command("run_arm_worker", once=True, stdout=self.out)
        output = self.out.getvalue()
        self.assertIn("ARM worker запущен.", output)
        self.assertIn("ARM worker остановлен.", output)
        self.assertEqual(warning.call_count, 2)
        thread_cls.return_value.start.assert_called_once()
        self.assertTrue(thread_cls.call_args.kwargs["daemon"])

    def test_once_processes_item_and_marks_heartbeat(self):
        run = AIModelTestRun.objects.create(run_id="arm-item")
        thread_cls = self._patches(reserve=("raw-1", {"run_id": run.run_id}))
        with patch.object(arm_worker.Command, "_execute") as execute:
            call_command("run_arm_worker", once=True, stdout=self.out)
        execute.assert_called_once_with({"run_id": run.run_id})
        run.refresh_from_db()
        self.assertIsNotNone(run.heartbeat_at)
        arm_worker.ack.assert_called_once_with("raw-1", arm_worker.QUEUE)
        thread_cls.return_value.start.assert_called_once()

    def test_once_exception_is_logged_and_run_marked_failed(self):
        self._patches(reserve=("raw-2", {"run_id": "arm-boom"}))
        run = AIModelTestRun.objects.create(
            run_id="arm-boom", status=AIModelTestRun.STATUS_RUNNING,
        )
        with patch.object(
            arm_worker.Command, "_execute", side_effect=RuntimeError("x" * 2500),
        ), patch.object(arm_worker.logger, "exception"):
            call_command("run_arm_worker", once=True, stdout=self.out)
        run.refresh_from_db()
        self.assertEqual(run.status, AIModelTestRun.STATUS_FAILED)
        self.assertIsNotNone(run.finished_at)
        self.assertEqual(len(run.error_message), 2000)
        arm_worker.ack.assert_called_once_with("raw-2", arm_worker.QUEUE)

    def test_exception_while_marking_failed_is_swallowed(self):
        self._patches(reserve=("raw-3", {"run_id": "arm-db-fail"}))
        fake_filter = MagicMock()
        fake_filter.update.side_effect = RuntimeError("db down")
        with patch.object(
            arm_worker.Command, "_execute", side_effect=RuntimeError("boom"),
        ), patch("ai.models.AIModelTestRun.objects.filter", side_effect=[
            MagicMock(), fake_filter,
        ]), patch.object(arm_worker.logger, "exception") as logged:
            call_command("run_arm_worker", once=True, stdout=self.out)
        self.assertEqual(logged.call_count, 2, logged.call_args_list)
        arm_worker.ack.assert_called_once_with("raw-3", arm_worker.QUEUE)

    def test_non_once_loop_stops_via_signal_handler(self):
        handlers = {}

        def fake_signal(signum, handler):
            handlers[signum] = handler

        def fake_reserve(timeout, queue):
            self.assertEqual((timeout, queue), (5, arm_worker.QUEUE))
            handlers[arm_worker.signal.SIGTERM](arm_worker.signal.SIGTERM, None)
            return None

        with patch.object(arm_worker.signal, "signal", side_effect=fake_signal), \
                patch.object(arm_worker.threading, "Thread"), \
                patch.object(arm_worker, "mark_worker_alive"), \
                patch.object(arm_worker, "requeue_processing", return_value=0), \
                patch.object(arm_worker, "reserve", side_effect=fake_reserve), \
                patch.object(arm_worker, "close_old_connections"), \
                patch.object(arm_runner, "reap_lost_worker_runs", return_value=0):
            call_command("run_arm_worker", once=False, stdout=self.out)
        self.assertIn("ARM worker остановлен.", self.out.getvalue())
        self.assertIn(arm_worker.signal.SIGTERM, handlers)
        self.assertIn(arm_worker.signal.SIGINT, handlers)


class RunPromptLabWorkerTests(TestCase):
    def setUp(self):
        self.out = io.StringIO()

    def _patches(self, **overrides):
        values = {
            "requeue_processing": 0,
            "reserve": None,
            "mark_worker_alive": MagicMock(),
            "ack": MagicMock(),
        }
        values.update(overrides)
        stack = [
            patch.object(lab_worker.signal, "signal"),
            patch.object(lab_worker.threading, "Thread"),
            patch.object(lab_worker, "mark_worker_alive", values["mark_worker_alive"]),
            patch.object(lab_worker, "requeue_processing", return_value=values["requeue_processing"]),
            patch.object(lab_worker, "reserve", return_value=values["reserve"]),
            patch.object(lab_worker, "ack", values["ack"]),
            patch.object(lab_worker, "close_old_connections"),
        ]
        mocks = []
        for patcher in stack:
            mocks.append(patcher.start())
            self.addCleanup(patcher.stop)
        return mocks[1]

    def test_once_empty_queue_and_requeue_warning(self):
        thread_cls = self._patches(requeue_processing=4)
        with patch.object(lab_worker.logger, "warning") as warning:
            call_command("run_prompt_lab_worker", once=True, stdout=self.out)
        output = self.out.getvalue()
        self.assertIn("Prompt lab worker запущен.", output)
        self.assertIn("Prompt lab worker остановлен.", output)
        warning.assert_called_once()
        thread_cls.return_value.start.assert_called_once()
        self.assertTrue(thread_cls.call_args.kwargs["daemon"])

    def test_once_processes_item_with_defaults(self):
        run = PromptLabRun.objects.create(run_id="lab-item")
        thread_cls = self._patches(reserve=("raw-lab", {
            "run_id": run.run_id, "run_pk": 42,
        }))
        with patch(
            "ai.runners.prompt_lab_runner._run_sequential",
        ) as sequential:
            call_command("run_prompt_lab_worker", once=True, stdout=self.out)
        sequential.assert_called_once_with(
            run_pk=42,
            run_id="lab-item",
            case_ids=[],
            model_keys=[],
            prompt_id="",
            session_id="",
        )
        run.refresh_from_db()
        self.assertIsNotNone(run.heartbeat_at)
        lab_worker.ack.assert_called_once_with("raw-lab")
        thread_cls.return_value.start.assert_called_once()

    def test_once_processes_item_with_full_payload(self):
        run = PromptLabRun.objects.create(run_id="lab-full")
        self._patches(reserve=("raw-full", {
            "run_id": run.run_id,
            "run_pk": 7,
            "case_ids": [1, 2],
            "model_keys": ["Web_A"],
            "prompt_id": "p1",
            "session_id": "sid",
        }))
        with patch(
            "ai.runners.prompt_lab_runner._run_sequential",
        ) as sequential:
            call_command("run_prompt_lab_worker", once=True, stdout=self.out)
        sequential.assert_called_once_with(
            run_pk=7,
            run_id="lab-full",
            case_ids=[1, 2],
            model_keys=["Web_A"],
            prompt_id="p1",
            session_id="sid",
        )

    def test_once_exception_marks_run_failed_and_truncates(self):
        self._patches(reserve=("raw-err", {
            "run_id": "lab-boom", "run_pk": 1,
        }))
        run = PromptLabRun.objects.create(
            run_id="lab-boom", status=PromptLabRun.STATUS_RUNNING,
        )
        with patch(
            "ai.runners.prompt_lab_runner._run_sequential",
            side_effect=RuntimeError("y" * 2500),
        ), patch.object(lab_worker.logger, "exception"):
            call_command("run_prompt_lab_worker", once=True, stdout=self.out)
        run.refresh_from_db()
        self.assertEqual(run.status, PromptLabRun.STATUS_FAILED)
        self.assertIsNotNone(run.finished_at)
        self.assertEqual(len(run.error_message), 2000)
        lab_worker.ack.assert_called_once_with("raw-err")

    def test_missing_run_pk_is_handled_as_failure(self):
        self._patches(reserve=("raw-missing", {"run_id": "lab-missing"}))
        run = PromptLabRun.objects.create(
            run_id="lab-missing", status=PromptLabRun.STATUS_RUNNING,
        )
        with patch.object(lab_worker.logger, "exception"):
            call_command("run_prompt_lab_worker", once=True, stdout=self.out)
        run.refresh_from_db()
        self.assertEqual(run.status, PromptLabRun.STATUS_FAILED)
        self.assertIn("run_pk", run.error_message)

    def test_failure_marking_error_is_swallowed(self):
        self._patches(reserve=("raw-db", {"run_id": "lab-db", "run_pk": 1}))
        fake_filter = MagicMock()
        fake_filter.update.side_effect = RuntimeError("db down")
        with patch(
            "ai.runners.prompt_lab_runner._run_sequential",
            side_effect=RuntimeError("boom"),
        ), patch("ai.models.PromptLabRun.objects.filter", side_effect=[
            MagicMock(), fake_filter,
        ]), patch.object(lab_worker.logger, "exception") as logged:
            call_command("run_prompt_lab_worker", once=True, stdout=self.out)
        self.assertEqual(logged.call_count, 2, logged.call_args_list)
        lab_worker.ack.assert_called_once_with("raw-db")

    def test_non_once_loop_stops_via_signal_handler(self):
        handlers = {}

        def fake_signal(signum, handler):
            handlers[signum] = handler

        def fake_reserve(timeout):
            self.assertEqual(timeout, 5)
            handlers[lab_worker.signal.SIGINT](lab_worker.signal.SIGINT, None)
            return None

        with patch.object(lab_worker.signal, "signal", side_effect=fake_signal), \
                patch.object(lab_worker.threading, "Thread"), \
                patch.object(lab_worker, "mark_worker_alive"), \
                patch.object(lab_worker, "requeue_processing", return_value=0), \
                patch.object(lab_worker, "reserve", side_effect=fake_reserve), \
                patch.object(lab_worker, "close_old_connections"):
            call_command("run_prompt_lab_worker", once=False, stdout=self.out)
        self.assertIn("Prompt lab worker остановлен.", self.out.getvalue())
        self.assertIn(lab_worker.signal.SIGTERM, handlers)
        self.assertIn(lab_worker.signal.SIGINT, handlers)
