"""Дополнительные тесты раннера лаборатории промптов.

Покрывают ветки, которые не задевают основные сценарии из test_find_error.py:
валидацию параметров, паузу/отмену без живого job, обработку ошибок
модели/фиксера, повторы DL-этапа, baseline-сбои, пересборку старых отчётов
и ленивые/полные снапшоты.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from ai.models import (
    AIRequestLog,
    FindErrorCase,
    FindErrorCaseGroup,
    FindErrorCaseLabel,
    Prompt,
    PromptLabResult,
    PromptLabRun,
    ProgrammingLanguage,
    SharedPrompt,
)


def _clear_lab_jobs(run_ids):
    from ai.runners import prompt_lab_runner

    with prompt_lab_runner._LAB_LOCK:
        for run_id in run_ids:
            prompt_lab_runner._LAB_JOBS.pop(run_id, None)


class _PromptLabFixtureMixin:
    def _make_fixture(self):
        self.user = get_user_model().objects.create_user(
            username=f"lab_extra_{uuid.uuid4().hex[:8]}", password="x", is_staff=True,
        )
        self.lang = ProgrammingLanguage.objects.create(
            language_name=f"C-MPA-{uuid.uuid4().hex[:6]}",
        )
        self.group = FindErrorCaseGroup.objects.create(
            dataset="lab-extra", name="Задача", source_ref=f"lab-extra/{uuid.uuid4().hex}",
            programming_language=self.lang, topic_name="Тема",
            statement="Условие задачи", file_extension=".mpc",
            dl_node_id=123, dl_course_id=1450, dl_task_id=456,
        )
        self.case = FindErrorCase.objects.create(
            group=self.group, name="1",
            source_ref=f"lab-extra/{uuid.uuid4().hex}/1",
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


class PromptLabHelpersExtraTests(_PromptLabFixtureMixin, TestCase):
    def setUp(self):
        self._make_fixture()

    def test_job_helpers_update_bump_and_missing_job(self):
        from ai.runners import prompt_lab_runner as runner

        run_id = uuid.uuid4().hex
        seeded = {
            "run_id": run_id, "status": "running", "total": 0, "done": 0,
            "errors": 0, "cancel": False, "pause": False, "dl_abort": False,
            "updated_at_ts": 0.0,
            "models": {"M": {"title": "M", "done": 0, "errors": 0}},
        }
        with runner._LAB_LOCK:
            runner._LAB_JOBS[run_id] = seeded
        self.addCleanup(_clear_lab_jobs, [run_id])

        runner._update_job(run_id, total=4)
        runner._update_job("missing", total=99)
        self.assertEqual(seeded["total"], 4)
        self.assertGreater(seeded["updated_at_ts"], 0.0)

        runner._bump_job(run_id, model_key="M", error=True)
        self.assertEqual(seeded["done"], 1)
        self.assertEqual(seeded["errors"], 1)
        self.assertEqual(seeded["models"]["M"]["done"], 1)
        self.assertEqual(seeded["models"]["M"]["errors"], 1)

        # Модель отсутствует в job — общий счётчик растёт, точечный нет.
        runner._bump_job(run_id, model_key="absent")
        self.assertEqual(seeded["done"], 2)
        self.assertEqual(seeded["errors"], 1)
        runner._bump_job("missing", model_key="M", error=True)

    def test_db_status_helpers_without_live_job_and_set_status(self):
        from ai.runners import prompt_lab_runner as runner

        paused = self._make_run(status=PromptLabRun.STATUS_PAUSED)
        self.assertEqual(runner._db_run_status(paused.run_id), PromptLabRun.STATUS_PAUSED)
        self.assertEqual(runner._db_run_status(""), "")
        self.assertEqual(runner._db_run_status("no-such-run"), "")
        self.assertTrue(runner._is_pause_requested(paused.run_id))
        self.assertFalse(runner._is_cancel_requested(paused.run_id))
        self.assertFalse(runner._should_stop(paused.run_id))

        PromptLabRun.objects.filter(pk=paused.pk).update(status=PromptLabRun.STATUS_CANCELLED)
        self.assertTrue(runner._is_cancel_requested(paused.run_id))
        self.assertTrue(runner._should_stop(paused.run_id))

        running = self._make_run()
        runner._set_db_status(running.run_id, PromptLabRun.STATUS_PAUSED)
        running.refresh_from_db()
        self.assertEqual(running.status, PromptLabRun.STATUS_PAUSED)

        done = self._make_run(status=PromptLabRun.STATUS_COMPLETED)
        runner._set_db_status(done.run_id, PromptLabRun.STATUS_FAILED)
        done.refresh_from_db()
        self.assertEqual(done.status, PromptLabRun.STATUS_COMPLETED)

    def test_wait_if_paused_updates_heartbeat_and_honours_cancel(self):
        from ai.runners import prompt_lab_runner as runner

        paused = self._make_run(status=PromptLabRun.STATUS_PAUSED)
        old_beat = timezone.now() - timedelta(minutes=10)
        PromptLabRun.objects.filter(pk=paused.pk).update(heartbeat_at=old_beat)
        with patch.object(runner, "_is_pause_requested", side_effect=[True, False]), \
             patch.object(runner, "_is_cancel_requested", return_value=False), \
             patch.object(runner.time, "monotonic", return_value=100.0), \
             patch.object(runner.time, "sleep") as sleep_mock:
            self.assertTrue(runner._wait_if_paused(paused.run_id))
        paused.refresh_from_db()
        self.assertGreater(paused.heartbeat_at, old_beat)
        sleep_mock.assert_called_once()

        with patch.object(runner, "_is_pause_requested", return_value=True), \
             patch.object(runner, "_is_cancel_requested",
                          side_effect=[False, True, True, True]), \
             patch.object(runner, "time", SimpleNamespace(monotonic=lambda: 1.0, sleep=lambda _s: None)):
            self.assertFalse(runner._wait_if_paused(paused.run_id))

    def test_resolve_models_skips_unknown_and_limits_count(self):
        from ai.runners.prompt_lab_runner import PromptLabError, _resolve_models

        handlers = {
            "Ollama_ok": {"title": "OK", "handler": object()},
            **{f"Ollama_{i}": {"title": f"M{i}", "handler": object()} for i in range(6)},
        }
        with patch("ai.runners.prompt_lab_runner.get_runtime_model_handlers",
                   return_value=handlers):
            models = _resolve_models([" ", "Groq_x", "missing", "Ollama_ok"])
            self.assertEqual([m["key"] for m in models], ["Ollama_ok"])
            with self.assertRaises(PromptLabError):
                _resolve_models([f"Ollama_{i}" for i in range(6)])

    def test_resolve_fixer_modes(self):
        from ai.runners.prompt_lab_runner import PromptLabError, _resolve_fixer

        model_a = {"key": "A", "title": "A", "handler": None}
        model_b = {"key": "B", "title": "B", "handler": None}
        with self.assertRaises(PromptLabError):
            _resolve_fixer("bogus", "", [model_a])
        self.assertEqual(_resolve_fixer(PromptLabRun.FIXER_SAME, "", [model_a]),
                         (PromptLabRun.FIXER_SAME, None))
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=[model_a]):
            self.assertEqual(_resolve_fixer(PromptLabRun.FIXER_ORACLE, "A", [model_b]),
                             (PromptLabRun.FIXER_ORACLE, model_a))
            self.assertEqual(_resolve_fixer(PromptLabRun.FIXER_FIXED, "A", [model_b]),
                             (PromptLabRun.FIXER_FIXED, model_a))
        with patch("ai.runners.prompt_lab_runner._resolve_models",
                   return_value=[model_a, model_b]):
            with self.assertRaises(PromptLabError):
                _resolve_fixer(PromptLabRun.FIXER_FIXED, "A", [model_a])

    def test_run_scope_names_reconstructs_from_case_ids(self):
        from ai.runners.prompt_lab_runner import run_scope_names

        run = self._make_run(language_name="", topic_name="")
        self.assertEqual(run_scope_names(run), (self.lang.language_name, "Тема"))

        empty = PromptLabRun.objects.create(
            run_id=uuid.uuid4().hex, status=PromptLabRun.STATUS_COMPLETED,
            case_ids=[],
        )
        self.assertEqual(run_scope_names(empty), ("—", "Без темы"))

        no_lang_group = FindErrorCaseGroup.objects.create(
            dataset="lab-extra", name="Без языка", source_ref=f"lab-extra/nolang/{uuid.uuid4().hex}",
            programming_language=None, topic_name="",
        )
        no_lang_case = FindErrorCase.objects.create(
            group=no_lang_group, name="2", source_ref=f"lab-extra/nolang/{uuid.uuid4().hex}/2",
            code="int x;",
        )
        old = PromptLabRun.objects.create(
            run_id=uuid.uuid4().hex, status=PromptLabRun.STATUS_COMPLETED,
            language_name="", topic_name="", case_ids=[no_lang_case.pk],
        )
        self.assertEqual(run_scope_names(old), ("—", "Без темы"))

    def test_raw_unknown_codes_without_codes_line(self):
        from ai.runners.prompt_lab_runner import _raw_unknown_codes

        self.assertEqual(_raw_unknown_codes("Просто разбор без служебной строки"), [])
        self.assertEqual(_raw_unknown_codes("КОДЫ: 3 99999"), [99999])

    def test_resolve_prompt_shared_and_invalid_modes(self):
        from ai.runners.prompt_lab_runner import PromptLabError, _resolve_prompt

        base = SharedPrompt.objects.filter(mode="find_error").first()
        if base is None:
            base = SharedPrompt.objects.create(
                prompt_name_ru="Базовый", prompt_text_ru="base text", mode="find_error",
            )
        else:
            base.prompt_text_ru = "base text"
            base.save(update_fields=["prompt_text_ru"])
        shared = SharedPrompt.objects.create(
            prompt_name_ru="Общий", prompt_text_ru="shared text",
            prompt_name_en="Shared",
        )
        prompt, name, text, base_text, snapshot_id = _resolve_prompt(f"shared_{shared.pk}")
        self.assertIsNone(prompt)
        self.assertEqual(name, str(shared))
        self.assertEqual(text, "shared text")
        self.assertEqual(base_text, "base text")
        self.assertIsNone(snapshot_id)

        with self.assertRaises(PromptLabError):
            _resolve_prompt("shared_99999999")
        with self.assertRaises(PromptLabError):
            _resolve_prompt("shared_not-a-number")
        with self.assertRaises(PromptLabError):
            _resolve_prompt(99999999)

        solve_shared = SharedPrompt.objects.create(
            prompt_name_ru="Реши", prompt_text_ru="solve", mode="solve_x",
        )
        with self.assertRaises(PromptLabError):
            _resolve_prompt(f"shared_{solve_shared.pk}")
        solve_prompt = Prompt.objects.create(
            mode="solve", prompt_name_ru="Реши", prompt_text_ru="x",
        )
        with self.assertRaises(PromptLabError):
            _resolve_prompt(solve_prompt.pk)
        self.assertEqual(_resolve_prompt(None)[3], "base text")
        self.assertEqual(_resolve_prompt("")[3], "base text")

    def test_feedback_text_formats_all_parts(self):
        from ai.runners.prompt_lab_runner import _feedback_text

        text = _feedback_text([
            {"test_number": 1, "input": "1 2", "expected_output": "3"},
            {"input": "only input"},
            {"test_number": 2},
        ])
        self.assertIn("Тест 1:", text)
        self.assertIn("Вход:\n1 2", text)
        self.assertIn("Ожидалось:\n3", text)
        self.assertIn("Тест ?:", text)
        self.assertIn("Вход:\nonly input", text)
        self.assertIn("Тест 2:", text)
        self.assertEqual(_feedback_text([]), "")

    def test_finish_run_log_swallows_aggregate_exception(self):
        from ai.runners.prompt_lab_runner import _finish_run_log

        class _BadResults:
            def aggregate(self, **kwargs):
                raise RuntimeError("db down")

        fake_run = SimpleNamespace(run_id=uuid.uuid4().hex, results=_BadResults())
        with patch("ai.runners.prompt_lab_runner.logger.exception") as log_mock:
            _finish_run_log(fake_run, PromptLabRun.STATUS_COMPLETED)
        log_mock.assert_called_once()


class PromptLabPipelineExtraTests(_PromptLabFixtureMixin, TestCase):
    def setUp(self):
        self._make_fixture()

    def _call_repair(self, run, *, fixer_mode=PromptLabRun.FIXER_SAME,
                     fixer_model=None, model=None, parsed=None, labels=None,
                     labels_known=True, detector_raw="Разбор.\nКОДЫ: 3"):
        from ai.runners.prompt_lab_runner import _run_repair_stage

        model = model or self._model(AsyncMock())
        return _run_repair_stage(
            run=run, run_id=run.run_id, case=self.case, model=model,
            fixer_mode=fixer_mode, fixer_model=fixer_model,
            parsed=[3] if parsed is None else parsed,
            labels=list(self.case.labels.all()) if labels is None else labels,
            labels_known=labels_known, detector_raw=detector_raw,
        )

    def test_call_model_retries_exception_and_model_error(self):
        from ai.runners.prompt_lab_runner import _call_model

        calls = {"n": 0}

        async def boom(message, client_id):
            calls["n"] += 1
            raise RuntimeError("provider down")

        with patch("ai.runners.prompt_lab_runner.time.sleep") as sleep_mock:
            response, exc = _call_model(boom, "msg", "cid")
        self.assertIsNone(response)
        self.assertIsInstance(exc, RuntimeError)
        self.assertEqual(calls["n"], 2)
        sleep_mock.assert_called_once()

        async def model_error(message, client_id):
            return ("ошибка модели", 0, True)

        with patch("ai.runners.prompt_lab_runner.time.sleep"):
            response, exc = _call_model(model_error, "msg", "cid")
        self.assertIsNone(response)
        self.assertIn("Модель вернула ошибку", str(exc))

    def test_run_cell_baseline_fresh_cancel_model_error_and_history_reset(self):
        from ai.runners import prompt_lab_runner as runner

        async def ok_handler(message, client_id):
            return ("Разбор.\nКОДЫ: 3", 5, False, False, 10)

        # 1) Свежий baseline в этом же прогоне — повторная проверка не нужна.
        run = self._make_run()
        FindErrorCase.objects.filter(pk=self.case.pk).update(
            baseline_status="failed",
            baseline_checked_at=timezone.now() + timedelta(seconds=1),
        )
        self.case.refresh_from_db()
        model = self._model(ok_handler)
        with patch.object(runner, "_ensure_baseline") as ensure_mock:
            runner._run_cell(
                run=run, run_id=run.run_id, case=self.case, model=model,
                models=[model], fixer_mode=PromptLabRun.FIXER_SAME,
                fixer_model=None, prompt_id=None, session_id="SID",
            )
        ensure_mock.assert_not_called()
        result = PromptLabResult.objects.get(run=run, model_key=model["key"], case=self.case)
        self.assertEqual(result.status, PromptLabResult.STATUS_OK)
        self.assertEqual(result.parsed_codes, [3])

        # 2) Отмена до сборки сообщения — строка результата не создаётся.
        cancel_run = self._make_run()
        with patch.object(runner, "_is_cancel_requested", return_value=True):
            runner._run_cell(
                run=cancel_run, run_id=cancel_run.run_id, case=self.case,
                model=self._model(ok_handler, key="CancelM"), models=[model],
                fixer_mode=PromptLabRun.FIXER_SAME, fixer_model=None,
                prompt_id=None, session_id="",
            )
        self.assertFalse(PromptLabResult.objects.filter(run=cancel_run).exists())

        # 3) Сбой модели сохраняется как статус error с сообщением.
        error_run = self._make_run()
        error_model = self._model(ok_handler, key="ErrorM")
        with patch.object(runner, "_call_model",
                          return_value=(None, RuntimeError("provider down"))):
            runner._run_cell(
                run=error_run, run_id=error_run.run_id, case=self.case,
                model=error_model, models=[error_model],
                fixer_mode=PromptLabRun.FIXER_SAME, fixer_model=None,
                prompt_id=None, session_id="",
            )
        result = PromptLabResult.objects.get(run=error_run, model_key="ErrorM")
        self.assertEqual(result.status, PromptLabResult.STATUS_ERROR)
        self.assertIn("provider down", result.error_message)
        self.assertIn("КОДЫ:", result.message)

        # 4) Сбой сброса истории не роняет ячейку.
        reset_run = self._make_run()
        reset_model = self._model(ok_handler, key="ResetM")
        with patch.object(runner._HISTORY, "reset", side_effect=RuntimeError("cache down")):
            runner._run_cell(
                run=reset_run, run_id=reset_run.run_id, case=self.case,
                model=reset_model, models=[reset_model],
                fixer_mode=PromptLabRun.FIXER_SAME, fixer_model=None,
                prompt_id=None, session_id="",
            )
        self.assertTrue(PromptLabResult.objects.filter(run=reset_run, model_key="ResetM").exists())

    def test_run_repair_stage_noop_errors_and_history_reset(self):
        run = self._make_run(pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR)
        labels = list(self.case.labels.all())

        # Oracle без размеченных меток (известно, что их нет).
        fields = self._call_repair(
            run, fixer_mode=PromptLabRun.FIXER_ORACLE, labels=[], labels_known=True,
        )
        self.assertEqual(fields["fix_status"], PromptLabResult.FIX_STATUS_NO_ERRORS)

        # Детектор не нашёл кодов — фиксер не вызывается.
        fields = self._call_repair(run, parsed=[])
        self.assertEqual(fields["fix_status"], PromptLabResult.FIX_STATUS_NO_ERRORS)

        # Исключение фиксера.
        with patch("ai.runners.prompt_lab_runner._call_model",
                   return_value=(None, RuntimeError("fixer down"))):
            fields = self._call_repair(run)
        self.assertEqual(fields["fix_status"], PromptLabResult.FIX_STATUS_ERROR)
        self.assertIn("fixer down", fields["fix_error"])

        # Пустой ответ фиксера.
        with patch("ai.runners.prompt_lab_runner._call_model",
                   return_value=(("Ответ без кода", 5), None)):
            fields = self._call_repair(run)
        self.assertEqual(fields["fix_status"], PromptLabResult.FIX_STATUS_ERROR)
        self.assertIn("не вернул код", fields["fix_error"])

        # Сбой HISTORY.reset в finally не мешает результату.
        async def fixed_handler(message, client_id):
            return ("```cmpa\nint b;\nvoid main() {}\n```", 5, False, False, 10)

        with patch("ai.runners.prompt_lab_runner._HISTORY.reset",
                   side_effect=RuntimeError("cache down")):
            fields = self._call_repair(run, model=self._model(fixed_handler))
        self.assertEqual(fields["fix_status"], PromptLabResult.FIX_STATUS_OK)
        self.assertIn("int b;", fields["fixed_code"])
        self.assertEqual(fields["fix_attempts"], 1)
        self.assertEqual(len(labels), 1)

    def test_run_dl_stage_guards(self):
        from ai.runners.prompt_lab_runner import _run_dl_stage

        run = self._make_run(pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR_TEST)
        labels = list(self.case.labels.all())
        fixed = "int b;\nvoid main() {}"

        with patch("ai.runners.prompt_lab_runner._should_stop", return_value=True):
            fields = _run_dl_stage(
                run=run, run_id=run.run_id, case=self.case, session_id="SID",
                parsed=[3], labels=labels, labels_known=True,
                fixer_model=self._model(AsyncMock()), detector_raw="", fixed_code=fixed,
            )
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_NOT_RUN)

        fields = _run_dl_stage(
            run=run, run_id=run.run_id, case=self.case, session_id="",
            parsed=[3], labels=labels, labels_known=True,
            fixer_model=self._model(AsyncMock()), detector_raw="", fixed_code=fixed,
        )
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_UNAUTHORIZED)

        self.group.dl_node_id = None
        self.group.save(update_fields=["dl_node_id"])
        self.case.group = self.group
        fields = _run_dl_stage(
            run=run, run_id=run.run_id, case=self.case, session_id="SID",
            parsed=[3], labels=labels, labels_known=True,
            fixer_model=self._model(AsyncMock()), detector_raw="", fixed_code=fixed,
        )
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_ERROR)

        self.group.dl_node_id = 123
        self.group.save(update_fields=["dl_node_id"])

        # baseline passed → DL-тест пропущен.
        self.case.baseline_status = "passed"
        fields = _run_dl_stage(
            run=run, run_id=run.run_id, case=self.case, session_id="SID",
            parsed=[3], labels=labels, labels_known=True,
            fixer_model=self._model(AsyncMock()), detector_raw="", fixed_code=fixed,
        )
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_SKIPPED)

        # unknown → _ensure_baseline; если он вернул error, DL пропущен.
        self.case.baseline_status = "unknown"

        def fake_baseline(case, session_id, run_id):
            case.baseline_status = "error"
            case.save(update_fields=["baseline_status"])

        with patch("ai.runners.prompt_lab_runner._ensure_baseline",
                   side_effect=fake_baseline) as ensure_mock:
            fields = _run_dl_stage(
                run=run, run_id=run.run_id, case=self.case, session_id="SID",
                parsed=[3], labels=labels, labels_known=True,
                fixer_model=self._model(AsyncMock()), detector_raw="", fixed_code=fixed,
            )
        ensure_mock.assert_called_once()
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_ERROR)

        self.case.baseline_status = "failed"
        fields = _run_dl_stage(
            run=run, run_id=run.run_id, case=self.case, session_id="SID",
            parsed=[3], labels=labels, labels_known=True,
            fixer_model=self._model(AsyncMock()), detector_raw="", fixed_code="",
        )
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_NOT_RUN)

        fields = _run_dl_stage(
            run=run, run_id=run.run_id, case=self.case, session_id="SID",
            parsed=[3], labels=labels, labels_known=True,
            fixer_model=self._model(AsyncMock()), detector_raw="",
            fixed_code=self.case.code,
        )
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_SKIPPED)
        self.assertIn("не изменил код", fields["dl_comment"])

    def _dl_call(self, run, *, results, fixer_model=None, labels=None,
                 labels_known=True, detector_raw="Разбор.\nКОДЫ: 3",
                 fixed_code="int b;\nvoid main() {}", **kwargs):
        from ai.runners.prompt_lab_runner import _run_dl_stage

        labels = list(self.case.labels.all()) if labels is None else labels
        if isinstance(results, list):
            side_effect = results
        else:
            side_effect = None
            return_value = results
        patch_kwargs = {"side_effect": side_effect} if side_effect is not None else {
            "return_value": results,
        }
        with patch("ai.runners.prompt_lab_runner._test_solution_on_dl", **patch_kwargs):
            return _run_dl_stage(
                run=run, run_id=run.run_id, case=self.case, session_id="SID",
                parsed=[3], labels=labels, labels_known=labels_known,
                fixer_model=fixer_model or self._model(AsyncMock()),
                detector_raw=detector_raw, fixed_code=fixed_code, **kwargs,
            )

    def test_run_dl_stage_status_variants(self):
        run = self._make_run(pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR_TEST)
        self.case.baseline_status = "failed"

        fields = self._dl_call(run, results={
            "verdict": None, "comment": "", "submit_error": "",
            "unauthorized": True, "queue_id": 0,
        })
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_UNAUTHORIZED)

        fields = self._dl_call(run, results={
            "verdict": None, "comment": "", "submit_error": "cancelled",
            "cancelled": True, "queue_id": 0,
        })
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_NOT_RUN)

        fields = self._dl_call(run, results={
            "verdict": None, "comment": "", "submit_error": "timeout: DL не ответил",
            "queue_id": 9,
        })
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_TIMEOUT)
        self.assertEqual(fields["dl_attempts"], 1)

        fields = self._dl_call(run, results={
            "verdict": None, "comment": "", "submit_error": "send-solution: 400",
            "queue_id": 0,
        })
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_ERROR)

        fields = self._dl_call(run, results={
            "verdict": "failed", "comment": "Wrong answer [test1]",
            "submit_error": "", "queue_id": 5,
        })
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_FAILED)
        self.assertEqual(fields["dl_queue_id"], 5)

        # Проверка стоп-флага внутри цикла попыток.
        run.max_repair_attempts = 2
        with patch("ai.runners.prompt_lab_runner._should_stop",
                   side_effect=[False, True]), \
             patch("ai.runners.prompt_lab_runner._test_solution_on_dl") as dl_mock:
            from ai.runners.prompt_lab_runner import _run_dl_stage

            fields = _run_dl_stage(
                run=run, run_id=run.run_id, case=self.case, session_id="SID",
                parsed=[3], labels=list(self.case.labels.all()), labels_known=True,
                fixer_model=self._model(AsyncMock()), detector_raw="",
                fixed_code="int b;\nvoid main() {}",
            )
        dl_mock.assert_not_called()
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_NOT_RUN)

    def test_run_dl_stage_retry_uses_feedback_and_fixer_code(self):
        run = self._make_run(
            pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR_TEST, max_repair_attempts=2,
        )
        self.case.baseline_status = "failed"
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
        seen_retry = {}

        async def fixer_handler(message, client_id):
            seen_retry["message"] = message
            return ("```cmpa\nint c;\nvoid main() {}\n```", 5, False, False, 10)

        fixer_model = self._model(fixer_handler, key="FixerM", title="Fixer")
        with patch("ai.runners.prompt_lab_runner._test_solution_on_dl",
                   side_effect=[failed, solved]) as dl_mock, \
             patch("ai.runners.prompt_lab_runner.fetch_failed_test_data",
                   return_value=test_data) as fetch_mock:
            fields = self._dl_call(
                run, results=[failed, solved], fixer_model=fixer_model,
                fixed_code="int b;\nvoid main() {}",
            )
            # side_effect in _dl_call is separate; call directly for shared mocks.
        # Повторяем напрямую с общими моками, чтобы проверить аргументы и итог.
        from ai.runners.prompt_lab_runner import _run_dl_stage

        with patch("ai.runners.prompt_lab_runner._test_solution_on_dl",
                   side_effect=[failed, solved]) as dl_mock, \
             patch("ai.runners.prompt_lab_runner.fetch_failed_test_data",
                   return_value=test_data) as fetch_mock:
            fields = _run_dl_stage(
                run=run, run_id=run.run_id, case=self.case, session_id="SID",
                parsed=[3], labels=list(self.case.labels.all()), labels_known=True,
                fixer_model=fixer_model, detector_raw="Разбор.\nКОДЫ: 3",
                fixed_code="int b;\nvoid main() {}",
            )
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_PASSED)
        self.assertEqual(fields["dl_attempts"], 2)
        self.assertEqual(fields["dl_queue_id"], 8)
        self.assertEqual(fields["dl_tests"], test_data)
        self.assertIn("int c;", fields["fixed_code"])
        self.assertEqual(dl_mock.call_count, 2)
        fetch_mock.assert_called_once_with("SID", 7, "Wrong answer [test1]")
        self.assertIn("1 2", seen_retry["message"])
        self.assertIn("Wrong answer [test1]", seen_retry["message"])

    def test_run_dl_stage_oracle_retry_and_break_conditions(self):
        from ai.runners.prompt_lab_runner import _run_dl_stage

        failed = {
            "verdict": "failed", "comment": "Wrong answer [test1]",
            "submit_error": "", "queue_id": 7,
        }
        run = self._make_run(
            pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR_TEST,
            fixer_mode=PromptLabRun.FIXER_ORACLE, max_repair_attempts=2,
        )
        self.case.baseline_status = "failed"
        labels = list(self.case.labels.all())

        async def fixer_handler(message, client_id):
            return ("```cmpa\nint c;\nvoid main() {}\n```", 5, False, False, 10)

        fixer_model = self._model(fixer_handler, key="FixerM")
        seen_message = {}

        async def capture_handler(message, client_id):
            seen_message["text"] = message
            return ("```cmpa\nint d;\nvoid main() {}\n```", 5, False, False, 10)

        with patch("ai.runners.prompt_lab_runner._test_solution_on_dl",
                   side_effect=[failed, {
                       "verdict": "solved", "comment": "OK",
                       "submit_error": "", "queue_id": 8,
                   }]), \
             patch("ai.runners.prompt_lab_runner.fetch_failed_test_data", return_value=[]):
            fields = _run_dl_stage(
                run=run, run_id=run.run_id, case=self.case, session_id="SID",
                parsed=[3], labels=labels, labels_known=True,
                fixer_model=self._model(capture_handler, key="OracleFixer"),
                detector_raw="", fixed_code="int b;\nvoid main() {}",
            )
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_PASSED)
        self.assertIn("int d;", fields["fixed_code"])

        # Сбой фиксера при повторе — цикл останавливается.
        run2 = self._make_run(
            pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR_TEST, max_repair_attempts=2,
        )
        with patch("ai.runners.prompt_lab_runner._test_solution_on_dl",
                   return_value=failed), \
             patch("ai.runners.prompt_lab_runner.fetch_failed_test_data", return_value=[]), \
             patch("ai.runners.prompt_lab_runner._call_model",
                   return_value=(None, RuntimeError("fixer down"))):
            fields = _run_dl_stage(
                run=run2, run_id=run2.run_id, case=self.case, session_id="SID",
                parsed=[3], labels=labels, labels_known=True,
                fixer_model=fixer_model, detector_raw="Разбор.\nКОДЫ: 3",
                fixed_code="int b;\nvoid main() {}",
            )
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_FAILED)
        self.assertEqual(fields["dl_attempts"], 1)

        # Пустой/неизменившийся код при повторе — тоже остановка.
        with patch("ai.runners.prompt_lab_runner._test_solution_on_dl",
                   return_value=failed), \
             patch("ai.runners.prompt_lab_runner.fetch_failed_test_data", return_value=[]), \
             patch("ai.runners.prompt_lab_runner._call_model",
                   return_value=(("Ответ без кода", 5), None)):
            fields = _run_dl_stage(
                run=run2, run_id=run2.run_id, case=self.case, session_id="SID",
                parsed=[3], labels=labels, labels_known=True,
                fixer_model=fixer_model, detector_raw="",
                fixed_code="int b;\nvoid main() {}",
            )
        self.assertEqual(fields["dl_status"], PromptLabResult.DL_STATUS_FAILED)
        self.assertNotIn("fixed_code", fields)

    def test_ensure_baseline_variants(self):
        from ai.runners.prompt_lab_runner import _ensure_baseline

        with patch("ai.runners.prompt_lab_runner._test_solution_on_dl",
                   side_effect=RuntimeError("db down")):
            _ensure_baseline(self.case, "SID", "run-1")
        self.case.refresh_from_db()
        self.assertEqual(self.case.baseline_status, "error")
        self.assertIn("db down", self.case.baseline_comment)

        with patch("ai.runners.prompt_lab_runner._test_solution_on_dl", return_value={
            "unauthorized": True, "comment": "401", "queue_id": 0,
        }):
            _ensure_baseline(self.case, "SID", "run-1")
        self.case.refresh_from_db()
        self.assertEqual(self.case.baseline_status, "error")
        self.assertEqual(self.case.baseline_comment, "401")

        with patch("ai.runners.prompt_lab_runner._test_solution_on_dl", return_value={
            "verdict": "solved", "comment": "OK", "queue_id": 5,
        }):
            _ensure_baseline(self.case, "SID", "run-1")
        self.case.refresh_from_db()
        self.assertEqual(self.case.baseline_status, "passed")
        self.assertFalse(self.case.is_behavioral)
        self.assertEqual(self.case.baseline_queue_id, 5)
        self.assertIsNotNone(self.case.baseline_checked_at)

        with patch("ai.runners.prompt_lab_runner._test_solution_on_dl", return_value={
            "verdict": "failed", "comment": "Wrong answer [test2]", "queue_id": 6,
        }):
            _ensure_baseline(self.case, "SID", "run-1")
        self.case.refresh_from_db()
        self.assertEqual(self.case.baseline_status, "failed")
        self.assertTrue(self.case.is_behavioral)
        self.assertEqual(self.case.baseline_reason, "wrong_answer")

        with patch("ai.runners.prompt_lab_runner._test_solution_on_dl", return_value={
            "verdict": "unknown", "comment": "", "queue_id": 0,
        }):
            _ensure_baseline(self.case, "SID", "run-1")
        self.case.refresh_from_db()
        self.assertEqual(self.case.baseline_status, "error")

    def test_mark_dl_abort_sets_live_flag_and_db_error(self):
        from ai.runners import prompt_lab_runner as runner

        run = self._make_run()
        with runner._LAB_LOCK:
            runner._LAB_JOBS[run.run_id] = {"dl_abort": False}
        self.addCleanup(_clear_lab_jobs, [run.run_id])
        runner._mark_dl_abort(run.run_id, "401 unauthorized")
        self.assertTrue(runner._LAB_JOBS[run.run_id]["dl_abort"])
        run.refresh_from_db()
        self.assertEqual(run.dl_error, "401 unauthorized")

        runner._mark_dl_abort(run.run_id, "")
        run.refresh_from_db()
        self.assertEqual(run.dl_error, "DL-сессия истекла")

    def test_save_result_with_comparison_and_detection_row(self):
        from ai.runners.prompt_lab_runner import _detection_row, _save_result

        run = self._make_run()
        model = self._model(AsyncMock())
        comparison = {
            "parsed": [3], "expected": [3], "matched": [3], "missed": [],
            "extra": [], "exact": True, "precision": 1.0, "recall": 1.0, "f1": 1.0,
        }
        _save_result(
            run, self.case, model, status=PromptLabResult.STATUS_OK,
            comparison=comparison,
        )
        result = PromptLabResult.objects.get(run=run, model_key=model["key"], case=self.case)
        self.assertEqual(result.parsed_codes, [3])
        self.assertEqual(result.expected_codes, [3])
        self.assertTrue(result.exact_match)
        self.assertEqual(result.precision, 1.0)
        self.assertEqual(_detection_row(result), {
            "parsed_codes": [3], "expected_codes": [3],
        })

        error_run = self._make_run()
        _save_result(error_run, self.case, model, status=PromptLabResult.STATUS_ERROR)
        error_result = PromptLabResult.objects.get(run=error_run, model_key=model["key"])
        self.assertIsNone(_detection_row(error_result))

        unscored_run = self._make_run()
        _save_result(
            unscored_run, self.case, model, status=PromptLabResult.STATUS_OK,
            metrics_status=PromptLabResult.METRICS_UNSCORED,
        )
        unscored_result = PromptLabResult.objects.get(run=unscored_run, model_key=model["key"])
        self.assertIsNone(_detection_row(unscored_result))

    def test_repair_metrics_and_report_error_bucket(self):
        from ai.runners.prompt_lab_runner import _build_report, _repair_metrics

        results = [
            SimpleNamespace(
                oracle=True, baseline_status="failed", fix_status=PromptLabResult.FIX_STATUS_NO_OP,
                dl_status=PromptLabResult.DL_STATUS_PASSED, dl_attempts=1,
                dl_failure_reason="",
            ),
            SimpleNamespace(
                oracle=False, baseline_status="passed", fix_status=PromptLabResult.FIX_STATUS_SKIPPED,
                dl_status=PromptLabResult.DL_STATUS_NOT_RUN, dl_attempts=0,
                dl_failure_reason="",
            ),
            SimpleNamespace(
                oracle=False, baseline_status="unknown", fix_status=PromptLabResult.FIX_STATUS_SKIPPED,
                dl_status=PromptLabResult.DL_STATUS_NOT_RUN, dl_attempts=0,
                dl_failure_reason="",
            ),
            SimpleNamespace(
                oracle=False, baseline_status="failed", fix_status=PromptLabResult.FIX_STATUS_NO_OP,
                dl_status=PromptLabResult.DL_STATUS_PASSED, dl_attempts=1,
                dl_failure_reason="",
            ),
            SimpleNamespace(
                oracle=False, baseline_status="failed", fix_status=PromptLabResult.FIX_STATUS_OK,
                dl_status=PromptLabResult.DL_STATUS_FAILED, dl_attempts=1,
                dl_failure_reason="compile_error",
            ),
        ]
        metrics = _repair_metrics(results)
        self.assertEqual(metrics["applicable"], 2)
        self.assertEqual(metrics["attempted"], 2)
        self.assertEqual(metrics["passed_first"], 1)
        self.assertEqual(metrics["passed_any"], 1)
        self.assertEqual(metrics["pass_at_1"], 0.5)
        self.assertEqual(metrics["no_op"], 1)
        self.assertEqual(metrics["compile_errors"], 1)

        run = self._make_run(status=PromptLabRun.STATUS_COMPLETED)
        PromptLabResult.objects.create(
            run=run, case=self.case, case_ref=self.case.source_ref,
            case_name=self.case.name, group_name=self.group.name,
            model_key="M", model_title="Model",
            status=PromptLabResult.STATUS_ERROR, error_message="boom",
        )
        report = _build_report(run)
        self.assertEqual(report["errors"], 1)
        self.assertEqual(report["models"][0]["errors"], 1)


class PromptLabRunnerExtraTests(_PromptLabFixtureMixin, TransactionTestCase):
    def setUp(self):
        self._make_fixture()

    def _wait(self, run, timeout=8.0):
        import time as _time

        deadline = _time.time() + timeout
        while _time.time() < deadline:
            run.refresh_from_db()
            if run.status not in (
                PromptLabRun.STATUS_RUNNING, PromptLabRun.STATUS_PAUSED,
            ):
                return run
            _time.sleep(0.05)
        self.fail("Прогон не завершился за отведённое время")

    def test_start_validates_pipeline_reference_attempts_and_executor(self):
        from ai.runners.prompt_lab_runner import PromptLabError, start_prompt_lab_run

        model = self._model(AsyncMock())
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=[model]), \
             patch("ai.runners.prompt_lab_runner._run_sequential"):
            with self.assertRaises(PromptLabError):
                start_prompt_lab_run(
                    user=self.user, case_ids=["bad", self.case.pk],
                    model_keys=["Ollama_test"], pipeline="bogus",
                )
            with self.assertRaises(PromptLabError):
                start_prompt_lab_run(
                    user=self.user, case_ids=[self.case.pk],
                    model_keys=["Ollama_test"], reference_mode="bogus",
                )
            with self.assertRaises(PromptLabError):
                start_prompt_lab_run(
                    user=self.user, case_ids=[self.case.pk],
                    model_keys=["Ollama_test"],
                    pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR,
                    max_repair_attempts=0,
                )
            with self.assertRaises(PromptLabError):
                start_prompt_lab_run(
                    user=self.user, case_ids=[self.case.pk],
                    model_keys=["Ollama_test"],
                    pipeline=PromptLabRun.PIPELINE_DETECT_REPAIR,
                    max_repair_attempts=4,
                )
            run = start_prompt_lab_run(
                user=self.user, case_ids=["bad", self.case.pk],
                model_keys=["Ollama_test"], executor="weird",
            )
        self.assertEqual(run.executor, PromptLabRun.EXECUTOR_INLINE)
        self.assertEqual(run.case_ids, [self.case.pk])
        self.addCleanup(_clear_lab_jobs, [run.run_id])

        # Redis недоступен → ветка inline-фолбэка. В production она падает:
        # PromptLabRun не имеет поля updated_at, а save() просит его обновить.
        with patch("ai.runners.prompt_lab_runner._resolve_models", return_value=[model]), \
             patch("ai.runners.prompt_lab_runner._run_sequential"), \
             patch("ai.services.job_queue.enqueue", return_value=False):
            with self.assertRaises(ValueError):
                start_prompt_lab_run(
                    user=self.user, case_ids=[self.case.pk],
                    model_keys=["Ollama_test"], executor="worker",
                )

    def test_run_sequential_cancelled_completed_and_resolve_error(self):
        from ai.runners.prompt_lab_runner import PromptLabError, _run_sequential

        cancelled = self._make_run(status=PromptLabRun.STATUS_CANCELLED)
        _run_sequential(cancelled.pk, cancelled.run_id, [], [], None, "")
        cancelled.refresh_from_db()
        self.assertEqual(cancelled.status, PromptLabRun.STATUS_CANCELLED)
        self.assertIsNotNone(cancelled.finished_at)

        completed = self._make_run(status=PromptLabRun.STATUS_COMPLETED)
        _run_sequential(completed.pk, completed.run_id, [], [], None, "")
        completed.refresh_from_db()
        self.assertEqual(completed.status, PromptLabRun.STATUS_COMPLETED)
        self.assertIsNone(completed.finished_at)

        failed = self._make_run()
        with patch("ai.runners.prompt_lab_runner._resolve_models",
                   side_effect=PromptLabError("нет моделей")):
            _run_sequential(failed.pk, failed.run_id, [], [], None, "")
        failed.refresh_from_db()
        self.assertEqual(failed.status, PromptLabRun.STATUS_FAILED)
        self.assertIn("нет моделей", failed.error_message)

    def test_run_sequential_cell_error_and_failed_error_save(self):
        from ai.runners import prompt_lab_runner as runner

        model = self._model(AsyncMock())
        run = self._make_run()
        with patch.object(runner, "_resolve_models", return_value=[model]), \
             patch.object(runner, "_run_cell", side_effect=RuntimeError("cell boom")), \
             patch.object(runner, "_is_cancel_requested", return_value=False):
            runner._run_sequential(run.pk, run.run_id, [self.case.pk], [model["key"]], None, "")
        run.refresh_from_db()
        self.assertEqual(run.status, PromptLabRun.STATUS_COMPLETED)
        result = PromptLabResult.objects.get(run=run, model_key=model["key"])
        self.assertEqual(result.status, PromptLabResult.STATUS_ERROR)
        self.assertIn("cell boom", result.error_message)

        # Сбой сохранения ошибки не роняет прогон (best-effort).
        run2 = self._make_run()
        with patch.object(runner, "_resolve_models", return_value=[model]), \
             patch.object(runner, "_run_cell", side_effect=RuntimeError("cell boom")), \
             patch.object(runner, "_save_result", side_effect=RuntimeError("db write failed")), \
             patch.object(runner, "_is_cancel_requested", return_value=False):
            runner._run_sequential(run2.pk, run2.run_id, [self.case.pk], [model["key"]], None, "")
        run2.refresh_from_db()
        self.assertEqual(run2.status, PromptLabRun.STATUS_COMPLETED)

    def test_run_sequential_pause_false_and_cancel_breaks(self):
        from ai.runners import prompt_lab_runner as runner

        model = self._model(AsyncMock())
        run = self._make_run()
        with patch.object(runner, "_resolve_models", return_value=[model]), \
             patch.object(runner, "_wait_if_paused", return_value=False), \
             patch.object(runner, "_run_cell") as cell_mock:
            runner._run_sequential(run.pk, run.run_id, [self.case.pk], [model["key"]], None, "")
        cell_mock.assert_not_called()
        run.refresh_from_db()
        self.assertEqual(run.status, PromptLabRun.STATUS_COMPLETED)

        cancelled = self._make_run()
        with patch.object(runner, "_resolve_models", return_value=[model]), \
             patch.object(runner, "_is_cancel_requested", return_value=True), \
             patch.object(runner, "_run_cell") as cell_mock:
            runner._run_sequential(
                cancelled.pk, cancelled.run_id, [self.case.pk], [model["key"]], None, "",
            )
        cell_mock.assert_not_called()
        cancelled.refresh_from_db()
        self.assertEqual(cancelled.status, PromptLabRun.STATUS_CANCELLED)

        after_case = self._make_run()
        with patch.object(runner, "_resolve_models", return_value=[model]), \
             patch.object(runner, "_run_cell"), \
             patch.object(runner, "_is_cancel_requested",
                          side_effect=[False, True, True, True, True]):
            runner._run_sequential(
                after_case.pk, after_case.run_id, [self.case.pk], [model["key"]], None, "",
            )
        after_case.refresh_from_db()
        self.assertEqual(after_case.status, PromptLabRun.STATUS_CANCELLED)

    def test_cancel_pause_resume_live_and_worker_paths(self):
        from ai.runners import prompt_lab_runner as runner

        run_id = uuid.uuid4().hex
        with runner._LAB_LOCK:
            runner._LAB_JOBS[run_id] = {"cancel": False, "pause": False}
        self.addCleanup(_clear_lab_jobs, [run_id])
        self.assertFalse(runner.cancel_prompt_lab_run(run_id))
        self.assertTrue(runner._LAB_JOBS[run_id]["cancel"])

        worker = self._make_run(
            status=PromptLabRun.STATUS_RUNNING,
            executor=PromptLabRun.EXECUTOR_WORKER,
        )
        self.assertTrue(runner.cancel_prompt_lab_run(worker.run_id))
        worker.refresh_from_db()
        self.assertEqual(worker.status, PromptLabRun.STATUS_CANCELLED)
        self.assertIsNone(worker.finished_at)

        live = self._make_run()
        with runner._LAB_LOCK:
            runner._LAB_JOBS[live.run_id] = {"cancel": False, "pause": False, "status": "running"}
        self.addCleanup(_clear_lab_jobs, [live.run_id])
        self.assertTrue(runner.pause_prompt_lab_run(live.run_id))
        self.assertTrue(runner._LAB_JOBS[live.run_id]["pause"])
        self.assertEqual(runner._LAB_JOBS[live.run_id]["status"], PromptLabRun.STATUS_PAUSED)
        live.refresh_from_db()
        self.assertEqual(live.status, PromptLabRun.STATUS_PAUSED)
        self.assertTrue(runner.resume_prompt_lab_run(live.run_id))
        self.assertFalse(runner._LAB_JOBS[live.run_id]["pause"])
        self.assertEqual(runner._LAB_JOBS[live.run_id]["status"], PromptLabRun.STATUS_RUNNING)
        live.refresh_from_db()
        self.assertEqual(live.status, PromptLabRun.STATUS_RUNNING)

        no_run_job_id = uuid.uuid4().hex
        with runner._LAB_LOCK:
            runner._LAB_JOBS[no_run_job_id] = {"cancel": False, "pause": False, "status": "running"}
        self.addCleanup(_clear_lab_jobs, [no_run_job_id])
        self.assertFalse(runner.cancel_prompt_lab_run(no_run_job_id))

    def test_snapshot_missing_orphan_legacy_interim_and_full(self):
        from ai.runners.prompt_lab_runner import get_prompt_lab_snapshot

        self.assertIsNone(get_prompt_lab_snapshot("no-such-run"))

        orphan = self._make_run(
            status=PromptLabRun.STATUS_RUNNING,
            executor=PromptLabRun.EXECUTOR_INLINE,
        )
        PromptLabRun.objects.filter(pk=orphan.pk).update(
            heartbeat_at=timezone.now() - timedelta(minutes=5),
        )
        snapshot = get_prompt_lab_snapshot(orphan.run_id, light=True)
        orphan.refresh_from_db()
        self.assertEqual(orphan.status, PromptLabRun.STATUS_FAILED)
        self.assertIn("Процесс потерян", orphan.error_message)
        self.assertEqual(snapshot["status"], PromptLabRun.STATUS_FAILED)

        # Старый сохранённый отчёт без total_cases пересобирается один раз.
        legacy = self._make_run(status=PromptLabRun.STATUS_COMPLETED)
        PromptLabResult.objects.create(
            run=legacy, case=self.case, case_ref=self.case.source_ref,
            case_name=self.case.name, group_name=self.group.name,
            model_key="M", model_title="Model",
            status=PromptLabResult.STATUS_OK, metrics_status="scored",
            parsed_codes=[3], expected_codes=[3], matched_codes=[3],
            exact_match=True, precision=1.0, recall=1.0, f1=1.0,
        )
        PromptLabRun.objects.filter(pk=legacy.pk).update(
            report={"models": [{"model_key": "M"}], "overall": {}},
        )
        snap = get_prompt_lab_snapshot(legacy.run_id, light=True)
        self.assertIn("total_cases", snap["report"]["models"][0])
        legacy.refresh_from_db()
        self.assertIn("total_cases", legacy.report["models"][0])

        # Промежуточный отчёт для идущего прогона.
        running = self._make_run(status=PromptLabRun.STATUS_RUNNING)
        PromptLabRun.objects.filter(pk=running.pk).update(heartbeat_at=timezone.now())
        interim = get_prompt_lab_snapshot(running.run_id, compute_report=True)
        self.assertTrue(interim["report"]["interim"])

        # light=False отдаёт тяжёлые поля результата.
        full_run = self._make_run(status=PromptLabRun.STATUS_COMPLETED)
        PromptLabResult.objects.create(
            run=full_run, case=self.case, case_ref=self.case.source_ref,
            case_name=self.case.name, group_name=self.group.name,
            model_key="M", model_title="Model", status=PromptLabResult.STATUS_OK,
            message="sent", raw_response="raw", fixed_code="fixed",
            dl_tests=[{"test_number": 1}],
        )
        full = get_prompt_lab_snapshot(full_run.run_id, light=False)
        item = full["results"][0]
        self.assertEqual(item["message"], "sent")
        self.assertEqual(item["raw_response"], "raw")
        self.assertEqual(item["fixed_code"], "fixed")
        self.assertEqual(item["dl_tests"], [{"test_number": 1}])
        light = get_prompt_lab_snapshot(full_run.run_id, light=True)
        self.assertNotIn("message", light["results"][0])
