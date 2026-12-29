# Генерируемый тестовый модуль (выделен из бывшего ai/tests.py).
# Mock-атрибуты на request — штатная Django-идиома; глушим проверки pyright.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, RequestFactory, TestCase, TransactionTestCase, override_settings
from pathlib import Path
import json
import requests
from datetime import timedelta
import time
import uuid
from django.http import HttpResponse
from django.utils import timezone
from unittest.mock import AsyncMock, MagicMock, patch
from types import SimpleNamespace
import os
from ai.models import ProgrammingLanguage, Task, TaskSolution, Topic
from io import StringIO

from .helpers import (
    async_to_sync_runner,
)


class AutorecoveryTests(TestCase):
    """ТЗ E: _maybe_autorecover_web_deepseek gating, annotation, and never-raise."""

    def _down_row(self, window_date, key="Web_DeepSeek"):
        from ai.models import AIModelAvailability
        return AIModelAvailability.objects.create(
            model_key=key,
            model_title="Web DeepSeek",
            is_available=False,
            window_date=window_date,
            last_message="down",
        )

    @override_settings(AI_WEB_DEEPSEEK_AUTORECOVERY=False)
    def test_disabled_flag_skips_restart_even_when_down(self):
        from ai.services.model_health import _maybe_autorecover_web_deepseek, get_health_window_date

        window_date = get_health_window_date()
        row = self._down_row(window_date)
        with patch("ai.services.model_health.restart_bot_pool") as mock_restart:
            _maybe_autorecover_web_deepseek({}, window_date)
            mock_restart.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(row.last_message, "down")

    # override_settings, а не env-зависимость: локальный режим (ai/core/env_mode.py)
    # ставит AI_WEB_DEEPSEEK_AUTORECOVERY=0, когда прокси нет, — без оверрайда
    # тест краснеет на чистой локальной базе (это и есть «Автоподъём... not
    # found in 'down'»: gate рано выходит и аннотации не пишет).
    @override_settings(AI_WEB_DEEPSEEK_AUTORECOVERY=True)
    def test_restart_failure_annotates_pool_unavailable(self):
        from ai.services.model_health import _maybe_autorecover_web_deepseek, get_health_window_date

        window_date = get_health_window_date()
        row = self._down_row(window_date)
        with patch("ai.services.model_health.restart_bot_pool", return_value=False):
            _maybe_autorecover_web_deepseek({}, window_date)
        row.refresh_from_db()
        self.assertIn("Автоподъём не удался", row.last_message)

    @override_settings(AI_WEB_DEEPSEEK_AUTORECOVERY=True)
    def test_restart_success_annotates_ok(self):
        from ai.services.model_health import _maybe_autorecover_web_deepseek, get_health_window_date

        window_date = get_health_window_date()
        row = self._down_row(window_date)
        with patch("ai.services.model_health.restart_bot_pool", return_value=True), \
                patch("ai.services.model_health._check_one_model",
                      return_value={"is_available": True, "last_message": "2",
                                    "last_http_code": 200, "response_time_ms": 1}), \
                patch("ai.services.model_health.time.sleep"):
            _maybe_autorecover_web_deepseek({}, window_date)
        row.refresh_from_db()
        self.assertIn("[автоподъём: ок]", row.last_message)

    def test_no_restart_when_web_deepseek_is_up(self):
        from ai.models import AIModelAvailability
        from ai.services.model_health import _maybe_autorecover_web_deepseek, get_health_window_date

        window_date = get_health_window_date()
        for key in ("Web_DeepSeek", "Web_DeepSeek_Thinking"):
            AIModelAvailability.objects.create(
                model_key=key, model_title=key, is_available=True, window_date=window_date,
            )
        with patch("ai.services.model_health.restart_bot_pool") as mock_restart:
            _maybe_autorecover_web_deepseek({}, window_date)
            mock_restart.assert_not_called()

class ModelHealthGuardTests(TestCase):
    """Serialization guard for run_model_health_check (multi-worker prod safety).

    The cold-boot race: N Daphne workers booting at once all see no
    AIModelHealthRun row for the window. get_or_create on the unique
    window_date lets only one process create; the rest must observe the
    winner's RUNNING/COMPLETED status and bail out without sweeping.
    """

    def _window(self):
        from ai.services.model_health import get_health_window_date
        return get_health_window_date()

    def test_bails_out_when_a_recent_running_run_exists(self):
        from ai.services.model_health import run_model_health_check
        from ai.models import AIModelHealthRun

        AIModelHealthRun.objects.create(
            window_date=self._window(),
            status=AIModelHealthRun.STATUS_RUNNING,
            started_at=timezone.now(),
            finished_at=None,
            error_message="",
        )
        # If the guard works, get_runtime_model_handlers is never called
        # (the function returns inside the atomic block before the sweep).
        with patch("ai.services.model_health.get_runtime_model_handlers") as mock_handlers:
            result = run_model_health_check(force=False)
            mock_handlers.assert_not_called()
        self.assertFalse(result)

    def test_bails_out_when_a_completed_run_exists(self):
        from ai.services.model_health import run_model_health_check
        from ai.models import AIModelHealthRun

        AIModelHealthRun.objects.create(
            window_date=self._window(),
            status=AIModelHealthRun.STATUS_COMPLETED,
            started_at=timezone.now(),
            finished_at=timezone.now(),
            error_message="",
        )
        with patch("ai.services.model_health.get_runtime_model_handlers") as mock_handlers:
            result = run_model_health_check(force=False)
            mock_handlers.assert_not_called()
        self.assertFalse(result)

    def test_trigger_refresh_respects_disable_env(self):
        """AI_DISABLE_HEALTH_SCHEDULER выключает self-heal без NameError.

        Regression: ``os.getenv`` в ``trigger_model_health_refresh_async``
        вызывался без ``import os`` — кнопка «Обновить состояние моделей»
        падала с «name 'os' is not defined».
        """
        from ai.services.model_health import trigger_model_health_refresh_async

        with patch.dict(os.environ, {"AI_DISABLE_HEALTH_SCHEDULER": "1"}):
            self.assertFalse(trigger_model_health_refresh_async())

    def test_cold_start_creates_run_and_completes_without_real_api(self):
        from ai.services.model_health import get_health_window_date, run_model_health_check
        from ai.models import AIModelHealthRun

        # No existing row -> this process becomes the creator and sweeps.
        # Empty handlers => _check_one_model persists "Handler not found" rows
        # without making any real network call.
        with patch("ai.services.model_health.get_runtime_model_handlers", return_value={}), \
                patch("ai.services.model_health._maybe_autorecover_web_deepseek"):
            result = run_model_health_check(force=False)
        self.assertTrue(result)
        run = AIModelHealthRun.objects.get(window_date=get_health_window_date())
        self.assertEqual(run.status, AIModelHealthRun.STATUS_COMPLETED)

    def test_force_does_not_double_run_a_recent_running_run(self):
        """force=True may re-run COMPLETED/stale runs, but must NOT bypass an
        actively-running (<45min) run. This is the cross-process TOCTOU guard:
        two concurrent --force / admin-refresh invocations only do a racy
        read-only pre-check, so the row lock inside run_model_health_check is
        the real serialization point — this guard must hold even for force.
        """
        from ai.services.model_health import run_model_health_check
        from ai.models import AIModelHealthRun

        AIModelHealthRun.objects.create(
            window_date=self._window(),
            status=AIModelHealthRun.STATUS_RUNNING,
            started_at=timezone.now(),
            finished_at=None,
            error_message="",
        )
        with patch("ai.services.model_health.get_runtime_model_handlers") as mock_handlers:
            result = run_model_health_check(force=True)
            mock_handlers.assert_not_called()
        self.assertFalse(result)

    def test_force_does_run_a_stale_running_run(self):
        """A RUNNING run started >45min ago is treated as stuck and force=True
        IS allowed to re-run it (that is what --force is for)."""
        from datetime import timedelta
        from ai.services.model_health import run_model_health_check
        from ai.models import AIModelHealthRun

        AIModelHealthRun.objects.create(
            window_date=self._window(),
            status=AIModelHealthRun.STATUS_RUNNING,
            started_at=timezone.now() - timedelta(minutes=60),
            finished_at=None,
            error_message="",
        )
        with patch("ai.services.model_health.get_runtime_model_handlers", return_value={}), \
                patch("ai.services.model_health._maybe_autorecover_web_deepseek"):
            result = run_model_health_check(force=True)
        self.assertTrue(result)

    def test_force_runs_a_completed_run(self):
        from ai.services.model_health import run_model_health_check
        from ai.models import AIModelHealthRun

        AIModelHealthRun.objects.create(
            window_date=self._window(),
            status=AIModelHealthRun.STATUS_COMPLETED,
            started_at=timezone.now(),
            finished_at=timezone.now(),
            error_message="",
        )
        with patch("ai.services.model_health.get_runtime_model_handlers", return_value={}), \
                patch("ai.services.model_health._maybe_autorecover_web_deepseek"):
            result = run_model_health_check(force=True)
        self.assertTrue(result)

    def test_autorecovery_never_raises_when_bot_pool_unreachable(self):
        """When restart_bot_pool() returns False, _maybe_autorecover tries to
        annotate the down models. A transient DB error there must not escape
        (docstring: 'Never raises'), so the surrounding health run is not
        flipped to FAILED."""
        from ai.services.model_health import _maybe_autorecover_web_deepseek
        from ai.models import AIModelAvailability

        window = self._window()
        AIModelAvailability.objects.create(
            window_date=window,
            model_key="Web_DeepSeek",
            model_title="t",
            is_available=False,
            last_message="down",
        )
        with patch("ai.services.model_health.restart_bot_pool", return_value=False), \
                patch("ai.services.model_health._save_availability", side_effect=Exception("DB down")):
            # Must not raise.
            _maybe_autorecover_web_deepseek({}, window)

class ModelRefreshProgressTests(TestCase):
    """Прогресс sweep'а обновления моделей (глобальная запись в меню
    «Процессы» + бар на странице статуса)."""

    def setUp(self):
        from ai.services import model_health
        model_health._refresh_progress.clear()

    def tearDown(self):
        from ai.services import model_health
        model_health._refresh_progress.clear()

    def _run_sweep(self, *extra_patches):
        from contextlib import ExitStack

        from ai.services.model_health import run_model_health_check
        # Пустые handlers: _check_one_model пишет "Handler not found" в БД
        # без сетевых вызовов (паттерн ModelHealthGuardTests).
        with ExitStack() as stack:
            stack.enter_context(patch("ai.services.model_health.get_runtime_model_handlers", return_value={}))
            stack.enter_context(patch("ai.services.model_health._maybe_autorecover_web_deepseek"))
            stack.enter_context(patch("ai.services.model_health._maybe_autorecover_kimi"))
            for extra in extra_patches:
                stack.enter_context(extra)
            return run_model_health_check(force=False)

    def test_completed_sweep_updates_progress(self):
        from ai.services.model_health import (
            MODEL_CATALOG_KEYS, get_refresh_progress, list_model_refresh_runs,
        )
        self.assertTrue(self._run_sweep())
        progress = get_refresh_progress()
        self.assertEqual(progress["status"], "completed")
        self.assertEqual(progress["total"], len(MODEL_CATALOG_KEYS))
        self.assertEqual(progress["completed"], progress["total"])
        self.assertEqual(progress["current"], "")
        self.assertTrue(progress["run_id"])
        # Запись для меню: running-окно не фильтрует, свежая завершённая видна.
        entry = list_model_refresh_runs()[0]
        self.assertEqual(entry["run_type"], "model_refresh")
        self.assertEqual(entry["page_url"], "/ai/admin/arm/models/")
        self.assertEqual(entry["status"], "completed")
        self.assertEqual(entry["total"], progress["total"])

    def test_failed_sweep_marks_progress_failed(self):
        from ai.services.model_health import get_refresh_progress
        self.assertFalse(self._run_sweep(
            patch("ai.services.model_health._check_one_model", side_effect=RuntimeError("boom")),
        ))
        progress = get_refresh_progress()
        self.assertEqual(progress["status"], "failed")
        self.assertEqual(progress["completed"], 0)

    def test_skipped_sweep_leaves_progress_intact(self):
        """Ранний return guard'а (уже идёт проверка) не должен перетирать
        живой прогресс посторонним состоянием."""
        from ai.services.model_health import (
            get_health_window_date, get_refresh_progress, run_model_health_check,
        )
        from ai.models import AIModelHealthRun
        sentinel = {
            "run_id": "sentinel", "status": "running", "total": 7,
            "completed": 2, "current": "X", "created_at_ts": 1.0, "updated_at_ts": 2.0,
        }
        with patch.dict("ai.services.model_health._refresh_progress", sentinel, clear=True):
            AIModelHealthRun.objects.create(
                window_date=get_health_window_date(),
                status=AIModelHealthRun.STATUS_RUNNING,
                started_at=timezone.now(),
                finished_at=None,
                error_message="",
            )
            with patch("ai.services.model_health.get_runtime_model_handlers") as mock_handlers:
                result = run_model_health_check(force=False)
                mock_handlers.assert_not_called()
            self.assertFalse(result)
            # Прогресс живого sweep'а не сбит «пустым» состоянием.
            self.assertEqual(get_refresh_progress(), sentinel)

    def test_stale_finished_entry_filtered_by_since_ts(self):
        from ai.services.model_health import list_model_refresh_runs
        now_ts = time.time()
        stale = {
            "run_id": "stale", "status": "completed", "total": 5, "completed": 5,
            "current": "", "created_at_ts": now_ts - 4000, "updated_at_ts": now_ts - 4000,
        }
        with patch.dict("ai.services.model_health._refresh_progress", stale, clear=True):
            # Завершённый старее окна уведомления — не виден.
            self.assertEqual(list_model_refresh_runs(since_ts=now_ts - 60), [])
            # Но при нулевом cutoff (внутренние вызовы) — виден.
            self.assertEqual(len(list_model_refresh_runs()), 1)

class HealthClassifierTests(SimpleTestCase):
    """Robust healthcheck classifier: a correct answer wins unless the reply is
    a definite API/client error. Loose stems (недоступ/подключени/ошибка) no
    longer flip a healthy '2' to down."""

    def _healthy(self, text):
        from ai.services.model_health import _is_healthy_response
        return _is_healthy_response(text)

    def test_plain_digit_is_healthy(self):
        self.assertTrue(self._healthy("2"))
        self.assertTrue(self._healthy(" 2 "))

    def test_correct_answer_with_loose_marker_word_still_healthy(self):
        # Regression: previously "недоступ" stem marked this down even though
        # the model answered correctly.
        self.assertTrue(self._healthy("Никаких ошибок нет, ответ: 2"))
        self.assertTrue(self._healthy("Подключение установлено. 2"))

    def test_word_form_with_punctuation_is_healthy(self):
        self.assertTrue(self._healthy("два."))
        self.assertTrue(self._healthy("two."))
        self.assertTrue(self._healthy("Two"))

    def test_wrong_digit_is_unhealthy(self):
        self.assertFalse(self._healthy("12"))
        self.assertFalse(self._healthy("3"))

    def test_empty_is_unhealthy(self):
        self.assertFalse(self._healthy(""))
        self.assertFalse(self._healthy(None))

    def test_definite_api_error_is_unhealthy_even_with_digit_nearby(self):
        self.assertFalse(self._healthy("Ошибка API (код 402): закончились кредиты"))
        # "2 минуты" must not rescue a rate-limit reply.
        self.assertFalse(self._healthy("rate limit, подождите 2 минуты"))
        self.assertFalse(self._healthy("Бот не авторизован"))
        self.assertFalse(self._healthy("Таймаут при подключении к серверу. Попробуйте позже."))

class HealthCheckTransientTests(SimpleTestCase):
    """Retry-decision helpers (no DB needed): transient detection + invoke."""

    def test_timeout_is_transient(self):
        from ai.services.model_health import _looks_transient
        self.assertTrue(_looks_transient("Таймаут при подключении к серверу. Попробуйте позже."))
        self.assertTrue(_looks_transient("Бот инициализируется слишком долго."))
        self.assertTrue(_looks_transient(""))

    def test_definite_api_error_is_not_transient(self):
        from ai.services.model_health import _looks_transient
        self.assertFalse(_looks_transient("Ошибка API (код 402): закончились кредиты"))
        self.assertFalse(_looks_transient("Бот не авторизован"))

    def test_exception_is_transient(self):
        from ai.services.model_health import _looks_transient
        self.assertTrue(_looks_transient("", exc=Exception("boom")))

    def test_invoke_returns_text_and_no_exc_on_success(self):
        from datetime import date
        from ai.services.model_health import _invoke_healthcheck

        async def handler(prompt, conv_id):
            return ("2", 1)

        text, elapsed, exc = _invoke_healthcheck(handler, date(2026, 1, 1), "K")
        self.assertEqual(text, "2")
        self.assertIsNone(exc)
        self.assertGreaterEqual(elapsed, 0)

    def test_invoke_returns_exc_on_failure(self):
        from datetime import date
        from ai.services.model_health import _invoke_healthcheck

        async def handler(prompt, conv_id):
            raise RuntimeError("network down")

        text, elapsed, exc = _invoke_healthcheck(handler, date(2026, 1, 1), "K")
        self.assertEqual(text, "")
        self.assertIsInstance(exc, RuntimeError)

class HealthCheckRetryTests(TestCase):
    """One retry on transient failure so a cold-start timeout on a now-working
    model is not persisted as down. Definite API errors are not retried."""

    def _window(self):
        from ai.services.model_health import get_health_window_date
        return get_health_window_date()

    def test_retries_once_on_transient_timeout_then_marks_up(self):
        from ai.services.model_health import _check_one_model

        state = {"n": 0}

        async def handler(prompt, conv_id):
            state["n"] += 1
            if state["n"] == 1:
                return ("Таймаут при подключении к серверу. Попробуйте позже.", "0")
            return ("2", 1)

        handler_info = {"handler": handler, "title": "Test"}
        with patch("ai.services.model_health.time.sleep"):
            result = _check_one_model("TestKey", "Test", handler_info, self._window())
        self.assertTrue(result["is_available"])
        self.assertEqual(result["last_http_code"], 200)
        self.assertEqual(state["n"], 2)

    def test_does_not_retry_on_definite_api_error(self):
        from ai.services.model_health import _check_one_model

        state = {"n": 0}

        async def handler(prompt, conv_id):
            state["n"] += 1
            return ("Ошибка API (код 402): закончились кредиты", "0")

        handler_info = {"handler": handler, "title": "Test"}
        with patch("ai.services.model_health.time.sleep"):
            result = _check_one_model("TestKey", "Test", handler_info, self._window())
        self.assertFalse(result["is_available"])
        self.assertEqual(result["last_http_code"], 402)
        self.assertEqual(state["n"], 1)

class PoolEmptyHealthCheckTests(TestCase):
    """Пустой бот-пул (0 готовых ботов) диагностируется напрямую по /health пула,
    без ask-пинга: против пустого пула любой запрос 429, и 3 ретрая с backoff'ом
    лишь тянут время. Ложится как unavailable с честным сообщением."""

    def _patch_pools(self, ds_state="", kimi_state=""):
        from ai.services import model_health
        ds, kimi = MagicMock(), MagicMock()
        ds.pool_state.return_value = ds_state
        kimi.pool_state.return_value = kimi_state
        ds.empty_pool_message.return_value = (
            "Бот-пул Web DeepSeek пуст: нет ни одного готового бота (Chromium не установлен или бот не залогинен)."
        )
        kimi.empty_pool_message.return_value = (
            "Бот-пул Kimi пуст: нет ни одного готового бота (Chromium не установлен или бот не залогинен)."
        )
        patcher = patch.object(
            model_health, "_WEB_POOL_CLIENTS",
            {"Web_DeepSeek": ds, "Web_DeepSeek_Thinking": ds, "Web_Kimi": kimi},
        )
        return patcher, ds, kimi

    def test_empty_pool_short_circuits_without_model_call(self):
        from ai.services.model_health import _check_one_model

        async def handler(prompt, conv_id):
            raise AssertionError("ask-пинг не должен вызываться при пустом пуле")

        handler_info = {"handler": handler, "title": "Web DeepSeek"}
        patcher, ds, _kimi = self._patch_pools(ds_state="empty", kimi_state="live")
        with patcher, patch("ai.services.model_health.time.sleep"):
            result = _check_one_model("Web_DeepSeek", "Web DeepSeek", handler_info, self._window_date())
        self.assertFalse(result["is_available"])
        self.assertEqual(result["last_http_code"], 429)
        self.assertIn("пуст", result["last_message"])
        self.assertIn("Web DeepSeek", result["last_message"])

    def test_healthy_pool_still_uses_ask_ping(self):
        from ai.services.model_health import _check_one_model

        async def handler(prompt, conv_id):
            return ("2", 1)

        handler_info = {"handler": handler, "title": "Web DeepSeek"}
        patcher, ds, _kimi = self._patch_pools(ds_state="live", kimi_state="")
        with patcher, patch("ai.services.model_health.time.sleep"):
            result = _check_one_model("Web_DeepSeek", "Web DeepSeek", handler_info, self._window_date())
        self.assertTrue(result["is_available"])
        ds.pool_state.assert_called_once()

    def test_pool_starting_still_uses_ask_ping(self):
        # Бот запускается («starting » 0) — пул считается живым: старт может
        # доехать, ask-пинг сохраняет прежний ретрай-протокол.
        from ai.services.model_health import _check_one_model

        async def handler(prompt, conv_id):
            return ("2", 1)

        handler_info = {"handler": handler, "title": "Web Kimi"}
        patcher, _ds, kimi = self._patch_pools(ds_state="live", kimi_state="live")
        with patcher, patch("ai.services.model_health.time.sleep"):
            result = _check_one_model("Web_Kimi", "Web Kimi", handler_info, self._window_date())
        self.assertTrue(result["is_available"])
        kimi.pool_state.assert_called_once()

    def _window_date(self):
        from ai.services.model_health import get_health_window_date
        return get_health_window_date()

class BotPoolEmptyReplyTests(SimpleTestCase):
    """ask() против мёртвого пула: после исчерпания ретраев 429/503 превращаются
    в честное «пул пуст» вместо лживых «ограничил частоту запросов» / «бот
    инициализируется». Живой пул (боты есть или запускаются) сохраняет старые
    тексты — они там честны."""

    def _client(self):
        from ai.model_clients._base import BotPoolClient
        return BotPoolClient(
            base_url="http://127.0.0.1:9999",
            model="deepseek",
            label="Web DeepSeek",
            provider="web_deepseek",
            site_label="DeepSeek",
            selector_doc="WebPools/sites/deepseek.js",
        )

    def _post(self, status_code, retry_after="1"):
        import requests
        response = requests.Response()
        response.status_code = status_code
        response.headers["Retry-After"] = retry_after
        response._content = b'{"error":"all bots busy"}'
        return response

    def test_empty_pool_429_becomes_honest_message(self):
        client = self._client()
        with patch("ai.model_clients._base.asyncio.to_thread", return_value=self._post(429)), \
             patch.object(client, "pool_state", return_value="empty"), \
             patch("ai.model_clients._base.asyncio.sleep"):
            text, tokens, is_error, _cut, _prompt = self._run_ask(client)
        self.assertTrue(is_error)
        self.assertEqual(tokens, 0)
        self.assertIn("пуст", text)
        self.assertIn("нет ни одного готового бота", text)

    def test_empty_pool_503_becomes_honest_message(self):
        # Пул спавнил бота «вечно» и тот не поднимается: к концу ретраев /health
        # не показывает ни ready/busy/starting — честное «пул пуст» вместо
        # «Бот инициализируется слишком долго».
        client = self._client()
        with patch("ai.model_clients._base.asyncio.to_thread", return_value=self._post(503)), \
             patch.object(client, "pool_state", return_value="empty"), \
             patch("ai.model_clients._base.asyncio.sleep"):
            text, _, is_error, _cut, _prompt = self._run_ask(client)
        self.assertTrue(is_error)
        self.assertIn("пуст", text)

    def test_busy_pool_429_keeps_rate_limit_text(self):
        from ai.model_clients.exceptions import map_http_error
        client = self._client()
        with patch("ai.model_clients._base.asyncio.to_thread", return_value=self._post(429)), \
             patch.object(client, "pool_state", return_value="live"), \
             patch("ai.model_clients._base.asyncio.sleep"):
            text, _, _, _cut, _prompt = self._run_ask(client)
        self.assertEqual(text, map_http_error(429, "web_deepseek"))

    def test_starting_pool_503_keeps_bot_init_text(self):
        client = self._client()
        with patch("ai.model_clients._base.asyncio.to_thread", return_value=self._post(503)), \
             patch.object(client, "pool_state", return_value="live"), \
             patch("ai.model_clients._base.asyncio.sleep"):
            text, _, _, _cut, _prompt = self._run_ask(client)
        self.assertIn("инициализируется", text)

    def _run_ask(self, client):
        import asyncio
        return asyncio.run(client.ask("ping", user_id=1, thinking=False))

class BotPoolGarbageAnswerTests(SimpleTestCase):
    """Пул ответил мусором (служебные данные сайта — гидрация) вместо ответа
    модели. Такой текст пользователю отдавать нельзя: клиент возвращает
    честную ошибку, а не «код регионов»."""

    def _client(self):
        from ai.model_clients._base import BotPoolClient
        return BotPoolClient(
            base_url="http://127.0.0.1:9999",
            model="deepseek",
            label="Web DeepSeek",
            provider="web_deepseek",
            site_label="DeepSeek",
            selector_doc="WebPools/sites/deepseek.js",
        )

    def _post(self, status_code, payload):
        response = requests.Response()
        response.status_code = status_code
        response._content = json.dumps(payload).encode("utf-8")
        return response

    def _post_ok(self, content):
        return self._post(200, {"ok": True, "data": {"content": content}})

    def _run_ask(self, client):
        import asyncio
        return asyncio.run(client.ask("ping", user_id=1, thinking=False))

    def test_hydration_payload_becomes_honest_error(self):
        client = self._client()
        junk = 'window.HYDRATION_INIT_STATE={"mutations":[],"queries":[{"dehydratedAt":1}]}'
        with patch("ai.model_clients._base.asyncio.to_thread", return_value=self._post_ok(junk)):
            text, tokens, is_error, _cut, _prompt = self._run_ask(client)
        self.assertTrue(is_error)
        self.assertEqual(tokens, 0)
        self.assertIn("служебные данные сайта", text)

    def test_next_data_becomes_honest_error(self):
        client = self._client()
        junk = '<script id="__NEXT_DATA__">{"props":{}}</script>'
        with patch("ai.model_clients._base.asyncio.to_thread", return_value=self._post_ok(junk)):
            text, _, is_error, _cut, _prompt = self._run_ask(client)
        self.assertTrue(is_error)
        self.assertIn("гидрация", text)

    def test_empty_answer_becomes_error(self):
        client = self._client()
        with patch("ai.model_clients._base.asyncio.to_thread", return_value=self._post_ok("   ")):
            text, _, is_error, _cut, _prompt = self._run_ask(client)
        self.assertTrue(is_error)
        self.assertIn("пустой ответ", text)

    def test_normal_answer_passes_through(self):
        client = self._client()
        content = "Вот решение:\n\n```asm\n.model small\n.code\nstart:\n  nop\n```"
        with patch("ai.model_clients._base.asyncio.to_thread", return_value=self._post_ok(content)):
            text, _, is_error, _cut, _prompt = self._run_ask(client)
        self.assertFalse(is_error)
        self.assertEqual(text, content)

    def test_prose_with_queries_word_is_not_garbage(self):
        # JSON-маркеры («queries») — мусор только в JSON-контексте; обычный
        # ответ модели проходит.
        client = self._client()
        content = "Сначала выполните queries, затем соберите результат из таблицы users."
        with patch("ai.model_clients._base.asyncio.to_thread", return_value=self._post_ok(content)):
            text, _, is_error, _cut, _prompt = self._run_ask(client)
        self.assertFalse(is_error)
        self.assertEqual(text, content)

    def test_pool_rejected_garbage_is_not_retried(self):
        # Пул сам отсёк мусор (reason=GARBAGE_ANSWER) → честная ошибка сразу,
        # без бесполезных retry-ов по 3×300с.
        client = self._client()
        payload = {"ok": False, "reason": "GARBAGE_ANSWER: marker:__NEXT_DATA__"}
        with patch("ai.model_clients._base.asyncio.to_thread", return_value=self._post(502, payload)) as to_thread, \
             patch("ai.model_clients._base.asyncio.sleep") as sleep:
            text, _, is_error, _cut, _prompt = self._run_ask(client)
        self.assertTrue(is_error)
        self.assertIn("служебные данные сайта", text)
        self.assertEqual(to_thread.call_count, 1)
        sleep.assert_not_called()

class HealthCheckOutputTests(SimpleTestCase):
    """`check_models_health --force` live per-model console line formatting."""

    def _capture(self, detail):
        from io import StringIO
        from ai.management.commands.check_models_health import Command

        cmd = Command()
        out = StringIO()
        cmd.stdout = out
        cmd._print_model_detail(detail)
        return out.getvalue()

    def test_healthy_model_prints_200_and_response(self):
        line = self._capture({
            "title": "DeepSeek V3", "is_available": True,
            "last_http_code": 200, "response_time_ms": 850,
            "last_message": "2",
        })
        self.assertIn("DeepSeek V3", line)
        self.assertIn("HTTP 200", line)
        self.assertIn("OK", line)
        self.assertIn("850ms", line)
        self.assertIn("| 2", line)

    def test_down_model_prints_error_code_and_message(self):
        line = self._capture({
            "title": "GigaChat", "is_available": False,
            "last_http_code": 402, "response_time_ms": 120,
            "last_message": "Ошибка API (код 402): закончились кредиты",
        })
        self.assertIn("HTTP 402", line)
        self.assertIn("FAIL", line)
        self.assertIn("закончились кредиты", line)

    def test_missing_code_shows_dash(self):
        line = self._capture({
            "title": "Bot", "is_available": False,
            "last_http_code": None, "response_time_ms": None,
            "last_message": "Health check exception: timeout",
        })
        self.assertIn("HTTP —", line)
        self.assertIn("| — |", line)

class OllamaNumPredictTests(SimpleTestCase):
    """Потолок генерации Ollama: env OLLAMA_NUM_PREDICT, дефолт 32768
    (4096 → 8192 → 16384 → 32768: think-рассуждения думающих моделей сжигают
    бюджет ДО кода — «выкусывание ответа»), env-переопределение и нижняя
    граница."""

    def test_default_32768_and_env_override(self):
        from ai.model_clients import ollama
        # Дефолт проверяем БЕЗ .env: локальный .env может задавать
        # OLLAMA_NUM_PREDICT (settings читает его через load_dotenv).
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OLLAMA_NUM_PREDICT", None)
            self.assertEqual(ollama._default_num_predict(), 32768)
        with patch.dict(os.environ, {"OLLAMA_NUM_PREDICT": "2048"}):
            self.assertEqual(ollama._default_num_predict(), 2048)
        with patch.dict(os.environ, {"OLLAMA_NUM_PREDICT": "16"}):
            # Слишком малые значения не допускаются (нижняя граница 1024).
            self.assertEqual(ollama._default_num_predict(), 1024)

class AskOllamaCutFlagTests(SimpleTestCase):
    """_ask_ollama: 4-й элемент кортежа — честный сигнал обреза от done_reason.
    Не «stop» (длина) → True; «stop» → False; пустой контент с непустым
    thinking: обрезанное рассуждение → True, иначе False."""

    @staticmethod
    def _run_with_chat_sync(result):
        """result — кортеж _chat_sync: (content, tokens, thinking, done_reason).

        Возвращает кортеж _ask_ollama: (текст, токены_ответа, is_error,
        обрезан, токены_промпта) — 5 элементов (контракт провайдеров)."""
        from asyncio import run as _run
        from unittest.mock import patch
        from ai.model_clients import ollama
        with patch.object(ollama, "_chat_sync", lambda *a, **kw: result):
            return _run(ollama._ask_ollama("msg", 1, "test:model"))

    def test_done_reason_stop_not_truncated(self):
        text, tokens, is_err, cut, _prompt, _cached = self._run_with_chat_sync(("ok", 5, "", "stop", 3))
        self.assertEqual((text, tokens, is_err, cut), ("ok", 5, False, False))

    def test_done_reason_length_truncated(self):
        text, tokens, is_err, cut, _prompt, _cached = self._run_with_chat_sync(("partial code block", 16384, "", "length", 3))
        self.assertEqual((text, tokens, is_err, cut), ("partial code block", 16384, False, True))

    def test_thinking_fallback_cut_flag(self):
        # content пуст, thinking есть — обрезанное рассуждение → флаг True
        text, tokens, is_err, cut, _prompt, _cached = self._run_with_chat_sync(("", 1998, "We need to think...", "length", 3))
        self.assertEqual((text, tokens, is_err, cut), ("We need to think...", 1998, False, True))
        # рассуждение дошло до конца, но контента не родил — не «обрез»
        text, tokens, is_err, cut, _prompt, _cached = self._run_with_chat_sync(("", 50, "all thinking done", "stop", 3))
        self.assertEqual((text, tokens, is_err, cut), ("all thinking done", 50, False, False))

    def test_empty_content_is_error(self):
        text, tokens, is_err, cut, _prompt, _cached = self._run_with_chat_sync(("", 0, "", "stop", 3))
        self.assertTrue(is_err)
        self.assertFalse(cut)
        self.assertIn("пустой ответ", text)

class OllamaNoThinkTests(SimpleTestCase):
    """Ретрай «без think» (Ollama API think=False — docs.ollama.com/
    capabilities/thinking: «false → request no thinking output»): поле уходит
    в запрос при think=False и НЕ подставляется вовсе при дефолте (совместимость
    со старыми SDK); пары «обычный → no-think» ищутся по имени handler'а;
    провайдер без переключателя → None. Думающие модели подводят протекшим
    reasoning'ом — ARM переспрашивает ту же модель в режиме «только ответ»."""

    @staticmethod
    def _fake_client(seen):
        class FakeMessage:
            content = "x"
            thinking = ""
        class FakeChunk:
            message = FakeMessage()
            done_reason = "stop"
            eval_count = 1
        class FakeClient:
            def chat(self, **kwargs):
                seen.update(kwargs)
                return [FakeChunk()]
        return FakeClient()

    def test_stream_once_forwards_think_false_and_default_omits(self):
        from ai.model_clients import ollama
        seen = {}
        with patch.object(ollama, "_get_client", lambda: self._fake_client(seen)):
            content, tokens, thinking, done, _prompt, _cached = ollama._stream_once("m", "msg", 0.7, 100, think=False)
        self.assertEqual(content, "x")
        self.assertEqual(seen.get("think"), False)
        # Дефолт — поле в запрос вообще не идёт (старые SDK без think-поля).
        seen.clear()
        with patch.object(ollama, "_get_client", lambda: self._fake_client(seen)):
            ollama._stream_once("m", "msg", 0.7, 100)
        self.assertNotIn("think", seen)

    def test_nothink_handler_calls_with_think_false(self):
        from asyncio import run as _run
        from ai.model_clients import ollama
        seen = {"think": "not-called"}
        def fake_chat_sync(model, msg, temperature, num_predict, think=None, images=None):
            seen["think"] = think
            return ("program p;", 5, "", "stop", 3)
        handler = ollama.nothink_handler(ollama.ask_Ollama_Gemma_4_Cloud_async)
        self.assertIsNotNone(handler)  # все Ollama-модели получили no-think пару
        with patch.object(ollama, "_chat_sync", fake_chat_sync):
            text, tokens, is_err, cut, _prompt, _cached = _run(handler("м", 1))  # 5-кортеж, как у основных
        self.assertEqual((text, tokens, is_err), ("program p;", 5, False))
        self.assertFalse(seen["think"])

    def test_get_no_think_handler_provider_dispatch(self):
        from ai.model_clients import get_no_think_handler
        from ai.model_clients import ollama, registry
        handler = registry.get("Ollama_Gemma_4_Cloud")["handler"]
        self.assertIs(get_no_think_handler(handler), ollama.nothink_handler(handler))
        # web-пул/фейк без ollama-модуля → обычный ретрай (переключателя нет).
        async def web_like(messages, conv_id):
            return None
        self.assertIsNone(get_no_think_handler(web_like))

    def test_supports_think_provider_dispatch(self):
        from ai.model_clients import supports_think
        from ai.model_clients import ollama, registry
        self.assertTrue(supports_think(registry.get("Ollama_Gemma_4_Cloud")["handler"]))
        self.assertTrue(supports_think(ollama.ask_Ollama_Gemma_4_Cloud_async))
        async def web_like(messages, conv_id):
            return None
        self.assertFalse(supports_think(web_like))

    def test_main_handler_forwards_client_think(self):
        # Клиентский переключатель: основной ollama-хендлер принимает kwarg
        # think и передаёт его в _chat_sync; None — поведение модели по умолчанию.
        from asyncio import run as _run
        from ai.model_clients import ollama
        seen = {"think": "not-called"}
        def fake_chat_sync(model, msg, temperature, num_predict, think=None, images=None):
            seen["think"] = think
            return ("код", 9, "", "stop", 3)
        with patch.object(ollama, "_chat_sync", fake_chat_sync):
            text, tokens, is_err, cut, _prompt, _cached = _run(
                ollama.ask_Ollama_Gemma_4_Cloud_async("м", 1, think=True))
        self.assertTrue(seen["think"])

class OllamaRegistryTests(SimpleTestCase):
    """Ollama-модели зарегистрированы в registry с правильными capabilities."""

    OLLAMA_KEYS = [
        "Ollama_Glm_5_3_Flash_Cloud",
        "Ollama_Glm_5_2_Cloud",
        "Ollama_DeepSeek_V4_1_Flash_Cloud",
        "Ollama_DeepSeek_V4_Pro_Cloud",
        "Ollama_Gemma_4_Cloud",
        "Ollama_Nemotron_3_Super_Cloud",
        "Ollama_Kimi_K2_7_Code_Cloud",
        "Ollama_Kimi_K2_6_Cloud",
        "Ollama_Gpt_Oss_20B_Cloud",
        "Ollama_Gpt_Oss_120B_Cloud",
        "Ollama_MiniMax_M3_1_Flash_Cloud",
        "Ollama_Beam_Cloud",
    ]

    # Ollama-модели с vision по их страницам в библиотеке Ollama. Все
    # остальные — thinking без vision; gpt-oss/minimax тоже стримят отдельное
    # поле thinking.
    VISION_KEYS = {
        "Ollama_Glm_5_3_Flash_Cloud",
        "Ollama_DeepSeek_V4_1_Flash_Cloud",
        "Ollama_Gemma_4_Cloud",
        "Ollama_Kimi_K2_7_Code_Cloud",
        "Ollama_Kimi_K2_6_Cloud",
        "Ollama_MiniMax_M3_1_Flash_Cloud",
    }

    def _expected_caps(self, key):
        return {
            "text": True,
            "vision": key in self.VISION_KEYS,
            "reasoning": True,
        }

    def test_registry_contains_ollama_models(self):
        from ai.model_clients import registry, ollama
        for key in self.OLLAMA_KEYS:
            self.assertIsNotNone(registry.get(key), f"Missing registry entry for {key}")
            self.assertTrue(callable(registry.handler(key)), f"No handler for {key}")
            self.assertEqual(
                registry.capabilities(key),
                self._expected_caps(key),
                f"Wrong capabilities for {key}",
            )
            self.assertTrue(
                callable(getattr(ollama, f"ask_{key}_async", None)),
                f"Missing ollama.ask_{key}_async",
            )

    def test_ollama_table_and_registry_in_sync(self):
        """Каждая модель OLLAMA_MODELS есть в registry, и наоборот — без рассинхрона."""
        from ai.model_clients import registry, ollama
        table_keys = set(ollama.OLLAMA_MODELS)
        for key in self.OLLAMA_KEYS:
            self.assertIn(key, table_keys, f"{key} missing from OLLAMA_MODELS table")
        for key in table_keys:
            self.assertIsNotNone(
                registry.get(key),
                f"OLLAMA_MODELS entry {key} is not registered in the model registry",
            )

    def test_ollama_models_table_matches_registry(self):
        from ai.model_clients import registry, ollama
        for key in self.OLLAMA_KEYS:
            self.assertIn(key, ollama.OLLAMA_MODELS)
            self.assertEqual(registry.handler(key), getattr(ollama, f"ask_{key}_async"))

    def test_module_defines_logger(self):
        import logging as _logging
        from ai.model_clients import ollama
        self.assertTrue(hasattr(ollama, "logger"))
        self.assertIsInstance(ollama.logger, _logging.Logger)

class OllamaHandlerTests(SimpleTestCase):
    """Handler вызывает ollama.Client.chat (СТРИМОМ) и возвращает (content, tokens, is_error).

    Стриминг обязателен: без него длинные генерации ARM-solve минутами ждут
    готовый ответ, и шлюз ollama.com рвёт соединение — httpx
    ServerDisconnectedError («Server disconnected without sending a response»).
    """

    @staticmethod
    def _stream(*pieces, eval_count=0):
        """Фейковые чанки стрима: контент по кускам, eval_count и done_reason
        в финальном чанке (contract _stream_once — 4-кортеж)."""
        from types import SimpleNamespace
        chunks = []
        for piece in pieces:
            chunks.append(SimpleNamespace(
                message=SimpleNamespace(content=piece), eval_count=0))
        chunks.append(SimpleNamespace(
            message=SimpleNamespace(content=""), eval_count=eval_count,
            done_reason="stop"))
        return iter(chunks)

    async def test_handler_streams_and_accumulates(self):
        from ai.model_clients import ollama
        with patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://ollama.com"), \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            # Контент приходит кусками — handler обязан собрать его в строку.
            mock_client.chat.return_value = self._stream("print", "(1", ")", eval_count=5)

            # Хендлеры генерируются динамически (make_table_handlers) — getattr,
            # чтобы линтер не ругался на отсутствующий атрибут.
            glm_5_2 = getattr(ollama, "ask_Ollama_Glm_5_2_Cloud_async")
            result = await glm_5_2("1+1=?", "client")
            self.assertEqual(result, ("print(1)", 5, False, False, 0, 0))
            mock_client.chat.assert_called_once()
            # Без tools= (обычный чат), но СТРИМОМ (stream=True) — иначе
            # ollama.com рвёт соединение на длинных генерациях.
            _, kwargs = mock_client.chat.call_args
            self.assertNotIn("tools", kwargs)
            self.assertIs(kwargs.get("stream"), True)

    async def test_deepseek_v4_1_flash_uses_cloud_model_id(self):
        """DeepSeek 4.1 Flash ходит через ollama.chat с model='deepseek-v4.1-flash:1214-cloud'."""
        from ai.model_clients import ollama
        with patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://ollama.com"), \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.chat.return_value = self._stream("ok", eval_count=1)

            deepseek_flash = getattr(ollama, "ask_Ollama_DeepSeek_V4_1_Flash_Cloud_async")
            result = await deepseek_flash("hi", "client")
            self.assertEqual(result, ("ok", 1, False, False, 0, 0))
            _, kwargs = mock_client.chat.call_args
            self.assertEqual(kwargs.get("model"), "deepseek-v4.1-flash:1214-cloud")

    async def test_gpt_oss_cloud_model_ids(self):
        """gpt-oss ходит через ollama.chat с model='gpt-oss:<size>b-cloud'."""
        from ai.model_clients import ollama
        for key, model_id in (
            ("Ollama_Gpt_Oss_20B_Cloud", "gpt-oss:20b-cloud"),
            ("Ollama_Gpt_Oss_120B_Cloud", "gpt-oss:120b-cloud"),
        ):
            with self.subTest(key=key):
                with patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
                     patch("ai.model_clients.ollama.OLLAMA_HOST", "https://ollama.com"), \
                     patch("ai.model_clients.ollama.Client") as mock_client_cls:
                    mock_client = mock_client_cls.return_value
                    mock_client.chat.return_value = self._stream("ok", eval_count=1)

                    handler = getattr(ollama, f"ask_{key}_async")
                    result = await handler("hi", "client")
                    self.assertEqual(result, ("ok", 1, False, False, 0, 0))
                    _, kwargs = mock_client.chat.call_args
                    self.assertEqual(kwargs.get("model"), model_id)

    async def test_cloud_guard_without_api_key(self):
        """Cloud host + пустой OLLAMA_API_KEY → guard-сообщение, без вызова Client."""
        from ai.model_clients import ollama
        with patch("ai.model_clients.ollama.OLLAMA_API_KEY", ""), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://ollama.com"), \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            gemma_4 = getattr(ollama, "ask_Ollama_Gemma_4_Cloud_async")
            result = await gemma_4("hi", "client")
            self.assertIn("Ollama API ключ не настроен", result[0])
            mock_client_cls.assert_not_called()

    @staticmethod
    def _thinking_stream(*thinking_pieces, eval_count=0):
        """Чанки с пустым content и текстом в отдельном поле thinking."""
        from types import SimpleNamespace
        chunks = []
        for piece in thinking_pieces:
            chunks.append(SimpleNamespace(
                message=SimpleNamespace(content="", thinking=piece), eval_count=0))
        chunks.append(SimpleNamespace(
            message=SimpleNamespace(content="", thinking=""), eval_count=eval_count))
        return iter(chunks)

    async def test_empty_content_falls_back_to_thinking(self):
        """gpt-oss:cloud кладёт ответ в поле thinking при пустом content —
        отдаём его пользователю, а не «пустой ответ»."""
        from ai.model_clients import ollama
        with patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://ollama.com"), \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.chat.return_value = self._thinking_stream(
                "Рассуждаю", " и отвечаю", eval_count=7)

            gpt_oss = getattr(ollama, "ask_Ollama_Gpt_Oss_20B_Cloud_async")
            result = await gpt_oss("hi", "client")
            # thinking-фолбэк: done_reason нет в чанках → не «length» → не обрез
            self.assertEqual(result, ("Рассуждаю и отвечаю", 7, False, False, 0, 0))

    async def test_empty_content_and_thinking_returns_error(self):
        """Пустые и content, и thinking → прежняя ошибка «пустой ответ»."""
        from ai.model_clients import ollama
        with patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://ollama.com"), \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.chat.return_value = self._stream("", eval_count=0)

            glm_5_2 = getattr(ollama, "ask_Ollama_Glm_5_2_Cloud_async")
            content, tokens, is_error, cut, _prompt, _cached = await glm_5_2("hi", "client")
            self.assertTrue(is_error)
            self.assertEqual(tokens, 0)
            self.assertFalse(cut)
            self.assertIn("пустой ответ", content)

    async def test_thinking_not_returned_when_think_disabled(self):
        """think=False — рассуждения просили выключить: пустой content + thinking
        не превращается в ответ (это утёкшая CoT, а не ответ)."""
        from ai.model_clients import ollama
        with patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://ollama.com"), \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.chat.return_value = self._thinking_stream(
                "Let me carefully analyze this problem", eval_count=7)

            gpt_oss = getattr(ollama, "ask_Ollama_Gpt_Oss_20B_Cloud_async")
            content, tokens, is_error, _cut, _prompt, _cached = await gpt_oss(
                "hi", "client", think=False)
            self.assertTrue(is_error)
            self.assertEqual(tokens, 0)
            self.assertIn("только рассуждения", content)
            self.assertNotIn("analyze", content)

    async def test_nothink_retry_never_returns_thinking(self):
        """ARM-ретрай «без think» (nothink_handler) при пустом content и
        рассуждениях в thinking отдаёт ошибку, а не CoT."""
        from ai.model_clients import ollama
        with patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://ollama.com"), \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.chat.return_value = self._thinking_stream(
                "The task: Find the value of an expression", eval_count=9)

            retry = ollama.nothink_handler(
                getattr(ollama, "ask_Ollama_Gpt_Oss_20B_Cloud_async"))
            content, _tokens, is_error, _cut, _prompt, _cached = await retry("hi", "client")
            self.assertTrue(is_error)
            self.assertIn("только рассуждения", content)

    async def test_thinking_always_model_translates_think_false_to_default(self):
        """GLM 5.3 Flash: think=false не глушит CoT, а переносит её в content —
        поэтому поле в запрос не идёт (think=None), а thinking отбрасывается."""
        from ai.model_clients import ollama
        self.assertTrue(ollama.OLLAMA_MODELS["Ollama_Glm_5_3_Flash_Cloud"].get("thinking_always"))
        with patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://ollama.com"), \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.chat.return_value = self._thinking_stream(
                "The task: Find the value of an expression", eval_count=11)

            glm_5_3 = getattr(ollama, "ask_Ollama_Glm_5_3_Flash_Cloud_async")
            content, _tokens, is_error, _cut, _prompt, _cached = await glm_5_3(
                "hi", "client", think=False)
            # think=False → поле не подставлено вовсе (иначе CoT утекла бы в content).
            self.assertNotIn("think", mock_client.chat.call_args.kwargs)
            # Рассуждение не стало ответом.
            self.assertTrue(is_error)
            self.assertIn("только рассуждения", content)

    async def test_thinking_always_nothink_handler_keeps_default_mode(self):
        """ARM-ретрай GLM 5.3: think никуда не передаётся, CoT не становится ответом."""
        from ai.model_clients import ollama
        with patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://ollama.com"), \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.chat.return_value = self._thinking_stream(
                "Let me carefully analyze this problem", eval_count=5)

            retry = ollama.nothink_handler(
                getattr(ollama, "ask_Ollama_Glm_5_3_Flash_Cloud_async"))
            content, _tokens, is_error, _cut, _prompt, _cached = await retry("hi", "client")
            self.assertNotIn("think", mock_client.chat.call_args.kwargs)
            self.assertTrue(is_error)
            self.assertIn("только рассуждения", content)

    async def test_nothink_retry_still_requests_think_false_for_others(self):
        """Модели с рабочим think=false по-прежнему получают think=False."""
        from ai.model_clients import ollama
        with patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://ollama.com"), \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.chat.return_value = self._stream("program p;", eval_count=5)

            retry = ollama.nothink_handler(
                getattr(ollama, "ask_Ollama_Gemma_4_Cloud_async"))
            result = await retry("hi", "client")
            self.assertEqual(result[0], "program p;")
            self.assertIs(mock_client.chat.call_args.kwargs.get("think"), False)

class OllamaRateLimitTests(SimpleTestCase):
    """Защита от 429 Ollama Cloud: per-process семафор + ретраи с backoff.

    Ollama Cloud лимитирует одновременные запросы по тарифу (не rpm) —
    превышение отдаёт 429 (ollama.ResponseError со status_code=429).
    """

    def setUp(self):
        from ai.model_clients import ollama
        ollama._reset_limiter()

    def tearDown(self):
        from ai.model_clients import ollama
        ollama._reset_limiter()

    @staticmethod
    def _stream(*pieces, eval_count=0):
        """Фейковые чанки стрима — как в OllamaHandlerTests (тот же формат чанков)."""
        chunks = []
        for piece in pieces:
            chunks.append(SimpleNamespace(
                message=SimpleNamespace(content=piece), eval_count=0))
        chunks.append(SimpleNamespace(
            message=SimpleNamespace(content=""), eval_count=eval_count,
            done_reason="stop"))
        return iter(chunks)

    @staticmethod
    def _429():
        from ollama import ResponseError
        return ResponseError("rate limit exceeded", status_code=429)

    async def test_429_retries_then_succeeds(self):
        """Первый вызов кидает 429, второй успешен — ретрай с паузой, без ошибки."""
        from ai.model_clients import ollama
        with patch.dict(os.environ, {"OLLAMA_MAX_RETRIES": "3"}), \
             patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://api.ollama.com"), \
             patch("ai.model_clients.ollama._sleep",
                   new=AsyncMock(return_value=None)) as mock_sleep, \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.chat.side_effect = [
                self._429(),
                self._stream("ok", eval_count=3),
            ]
            glm_5_2 = getattr(ollama, "ask_Ollama_Glm_5_2_Cloud_async")
            result = await glm_5_2("hi", "client")
            self.assertEqual(result, ("ok", 3, False, False, 0, 0))
            self.assertEqual(mock_client.chat.call_count, 2)
            self.assertEqual(mock_sleep.await_count, 1)
            delay = mock_sleep.await_args.args[0]
            self.assertGreater(delay, 0)
            self.assertLessEqual(delay, 30 * 1.2)

    async def test_429_exhausted_returns_friendly(self):
        """Все ретраи исчерпаны → friendly-сообщение map_http_error с растущими паузами."""
        from ai.model_clients import ollama
        from ai.model_clients.exceptions import map_http_error
        with patch.dict(os.environ, {"OLLAMA_MAX_RETRIES": "3"}), \
             patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://api.ollama.com"), \
             patch("ai.model_clients.ollama._sleep",
                   new=AsyncMock(return_value=None)) as mock_sleep, \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.chat.side_effect = self._429()
            glm_5_2 = getattr(ollama, "ask_Ollama_Glm_5_2_Cloud_async")
            content, tokens, is_error, cut, _prompt, _cached = await glm_5_2("hi", "client")
            # 1 первая попытка + 3 ретрая
            self.assertEqual(mock_client.chat.call_count, 4)
            self.assertTrue(is_error)
            self.assertFalse(cut)
            self.assertEqual(tokens, 0)
            self.assertEqual(content, map_http_error(429, "ollama"))
            self.assertNotIn("status code", content)
            # Лестница пауз ~5 / ~15 / ~30 сек (джиттер ±20%).
            delays = [c.args[0] for c in mock_sleep.await_args_list]
            self.assertEqual(len(delays), 3)
            for actual, base in zip(delays, (5.0, 15.0, 30.0)):
                self.assertGreaterEqual(actual, base * 0.8)
                self.assertLessEqual(actual, base * 1.2)

    async def test_other_response_error_not_retried(self):
        """ResponseError с иным кодом (500) не ретраится — прежний текст ошибки."""
        from ai.model_clients import ollama
        from ollama import ResponseError
        with patch.dict(os.environ, {"OLLAMA_MAX_RETRIES": "3"}), \
             patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://api.ollama.com"), \
             patch("ai.model_clients.ollama._sleep", new=AsyncMock(return_value=None)) as mock_sleep, \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            mock_client.chat.side_effect = ResponseError("boom", status_code=500)
            glm_5_2 = getattr(ollama, "ask_Ollama_Glm_5_2_Cloud_async")
            content, tokens, is_error, cut, _prompt, _cached = await glm_5_2("hi", "client")
            self.assertEqual(mock_client.chat.call_count, 1)
            self.assertTrue(is_error)
            self.assertFalse(cut)
            self.assertIn("Ошибка Ollama API:", content)
            mock_sleep.assert_not_awaited()

    async def test_semaphore_limits_concurrency(self):
        """OLLAMA_MAX_CONCURRENCY=1 → вызовы строго по одному, очередь, не отказ."""
        import asyncio
        from ai.model_clients import ollama
        with patch.dict(os.environ, {"OLLAMA_MAX_CONCURRENCY": "1"}), \
             patch("ai.model_clients.ollama.OLLAMA_API_KEY", "test-key"), \
             patch("ai.model_clients.ollama.OLLAMA_HOST", "https://api.ollama.com"), \
             patch("ai.model_clients.ollama.Client") as mock_client_cls:
            mock_client = mock_client_cls.return_value
            active = {"now": 0, "max": 0}

            def fake_chat(**kwargs):
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
                time.sleep(0.02)
                active["now"] -= 1
                return self._stream("ok", eval_count=1)

            mock_client.chat.side_effect = fake_chat
            handler = getattr(ollama, "ask_Ollama_Glm_5_2_Cloud_async")
            results = await asyncio.gather(
                *(handler(f"msg{i}", "client") for i in range(4))
            )
            self.assertEqual(active["max"], 1)
            self.assertEqual(len(results), 4)
            self.assertTrue(all(r == ("ok", 1, False, False, 0, 0) for r in results))

class OllamaPrefixCacheTests(SimpleTestCase):
    """Ollama prefix-cache: prompt_eval_cached_count читается из чанка,
    keep_alive уходит в запрос, метрика учитывает cached/prompt токены."""

    @staticmethod
    def _chunks(cached_count=None, prompt_count=10, eval_count=2):
        from types import SimpleNamespace
        final = SimpleNamespace(
            message=SimpleNamespace(content="ok"),
            eval_count=eval_count,
            prompt_eval_count=prompt_count,
            done_reason="stop",
        )
        if cached_count is not None:
            final.prompt_eval_cached_count = cached_count
        return [final]

    def test_stream_once_returns_prompt_and_cached_tokens(self):
        from ai.model_clients import ollama

        chunks = self._chunks(cached_count=8, prompt_count=10)

        class FakeClient:
            def __init__(self):
                self.kwargs = {}

            def chat(self, **kwargs):
                self.kwargs = kwargs
                return chunks

        client = FakeClient()
        with patch.object(ollama, "_get_client", lambda: client), \
             patch("ai.core.metrics.record_ollama_cache") as metric:
            result = ollama._stream_once("m", "msg", 0.7, 100)
        self.assertEqual(result, ("ok", 2, "", "stop", 10, 8))
        self.assertEqual(client.kwargs.get("keep_alive"), ollama._keep_alive())
        metric.assert_called_once_with(10, 8)

    def test_stream_once_without_cached_field_is_backward_compatible(self):
        from ai.model_clients import ollama

        chunks = self._chunks(cached_count=None, prompt_count=0, eval_count=1)

        class FakeClient:
            def chat(self, **kwargs):
                return chunks

        with patch.object(ollama, "_get_client", lambda: FakeClient()), \
             patch("ai.core.metrics.record_ollama_cache") as metric:
            result = ollama._stream_once("m", "msg", 0.7, 100)
        self.assertEqual(result, ("ok", 1, "", "stop", 0, 0))
        metric.assert_not_called()

    def test_keep_alive_env_override_and_numeric(self):
        from ai.model_clients import ollama

        with patch.dict(os.environ, {"OLLAMA_KEEP_ALIVE": "30m"}):
            self.assertEqual(ollama._keep_alive(), "30m")
        with patch.dict(os.environ, {"OLLAMA_KEEP_ALIVE": "-1"}):
            self.assertEqual(ollama._keep_alive(), -1)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OLLAMA_KEEP_ALIVE", None)
            self.assertEqual(ollama._keep_alive(), "10m")

    def test_chat_sync_forwards_cached_tokens_and_keep_alive(self):
        from ai.model_clients import ollama

        chunks = self._chunks(cached_count=4, prompt_count=6)

        class FakeClient:
            def __init__(self):
                self.kwargs = {}

            def chat(self, **kwargs):
                self.kwargs = kwargs
                return chunks

        client = FakeClient()
        with patch.object(ollama, "_get_client", lambda: client):
            result = ollama._chat_sync("m", "msg", 0.7, 100)
        self.assertEqual(result[4:], (6, 4))
        self.assertIn("keep_alive", client.kwargs)


class IsOutputTruncatedTests(SimpleTestCase):
    """is_output_truncated: обрез по факту tokens >= потолка провайдера
    (обрезка только при известном потолке — false positives хуже пропусков)."""

    def test_ollama_cut_at_num_predict(self):
        from ai.model_clients import is_output_truncated
        with patch.dict(os.environ, {"OLLAMA_NUM_PREDICT": "16384"}):
            self.assertFalse(is_output_truncated("Ollama_DeepSeek_V4_1_Flash_Cloud", 0))
            self.assertFalse(is_output_truncated("Ollama_DeepSeek_V4_1_Flash_Cloud", 16383))
            self.assertTrue(is_output_truncated("Ollama_DeepSeek_V4_1_Flash_Cloud", 16384))
        with patch.dict(os.environ, {"OLLAMA_NUM_PREDICT": "2048"}):
            self.assertFalse(is_output_truncated("Ollama_DeepSeek_V4_1_Flash_Cloud", 2047))
            self.assertTrue(is_output_truncated("Ollama_DeepSeek_V4_1_Flash_Cloud", 2048))

    def test_unknown_provider_is_never_truncated(self):
        from ai.model_clients import is_output_truncated
        self.assertFalse(is_output_truncated("Web_DeepSeek", 99999))
        self.assertFalse(is_output_truncated("Web_Kimi", 99999))
        self.assertFalse(is_output_truncated("", 16384))

    def _fake_registry(self, module_name):
        from ai.model_clients import registry

        class _FakeHandler:
            __module__ = module_name

        return {"handler": _FakeHandler()}

    def test_openrouter_ceiling_from_table(self):
        """Выкусывание для ВСЕХ моделей, а не только Ollama/SambaNova:
        потолок OpenRouter = max_tokens его таблицы моделей."""
        from ai.model_clients import is_output_truncated, registry
        with patch.object(
            registry, "get",
            lambda key: self._fake_registry("ai.model_clients.openrouter"),
        ):
            self.assertTrue(is_output_truncated("OR_GPT_OSS_20B", 8000))
            self.assertFalse(is_output_truncated("OR_GPT_OSS_20B", 7999))

    def test_groq_ceiling_from_table(self):
        from ai.model_clients import is_output_truncated, registry
        with patch.object(
            registry, "get",
            lambda key: self._fake_registry("ai.model_clients.groq"),
        ):
            self.assertTrue(is_output_truncated("Groq_Gpt_Oss_120B", 4096))
            self.assertFalse(is_output_truncated("Groq_Gpt_Oss_120B", 4095))

    def test_sambanova_ceiling_from_table(self):
        # Провайдер определяется по __module__ обработчика из реестра (ключи
        # SambaNova без префикса). В тестовых сеттингах SambaNova отключена —
        # подменяем registry.get на заглушку с фейковым handler'ом модуля.
        from ai.model_clients import is_output_truncated, registry

        class _FakeSambanovaHandler:
            __module__ = "ai.model_clients.sambanova"

        with patch.object(registry, "get", lambda key: {"handler": _FakeSambanovaHandler()}):
            self.assertTrue(is_output_truncated("DeepSeek_V3_1", 9000))
            self.assertFalse(is_output_truncated("DeepSeek_V3_1", 8999))
        # Через префиксный fallback SambaNova не ловится (без реестра —
        # консервативно «не обрезан»).
        self.assertFalse(is_output_truncated("DeepSeek_V3_1", 9000))

class EmptyResponseDetectionTests(SimpleTestCase):
    """Пустой ответ модели должен детектиться на уровне провайдера и
    возвращаться как 3-кортеж ``is_error=True`` — осмысленное сообщение вместо
    «успеха» с пустым текстом или плейсхолдером, обходящим нижестоящие гарды."""

    def test_extract_choice_content_returns_empty_not_placeholder(self):
        from ai.model_clients.exceptions import extract_choice_content

        self.assertEqual(extract_choice_content({"choices": [{"message": {"content": ""}}]}), "")
        self.assertEqual(extract_choice_content({"choices": [{"message": {}}]}), "")
        self.assertEqual(extract_choice_content({}), "")
        # Плейсхолдер «Пустой ответ от модели.» удалён — он обходил empty-гарды.
        for obj in (
            {"choices": [{"message": {"content": ""}}]},
            {"choices": [{"message": {}}]},
            {},
        ):
            self.assertNotIn("Пустой ответ", extract_choice_content(obj))

    def test_sambanova_empty_returns_error_3tuple(self):
        from ai.model_clients import sambanova

        class FakeResponse:
            status_code = 200
            text = '{"choices": [{"message": {"content": ""}}], "usage": {"completion_tokens": 0}}'

        with patch("ai.model_clients.sambanova.requests") as mock_req:
            mock_req.post.return_value = FakeResponse()
            mock_req.exceptions = __import__("requests").exceptions
            result = sambanova._ask_sambanova_model_async("hi", 0, "Model", max_tokens=8)
            content, tokens, is_error, _cut, _prompt = async_to_sync_runner(result)
        self.assertTrue(is_error)
        self.assertEqual(tokens, 0)
        self.assertIn("пустой ответ", content.lower())

    def test_sambanova_nonempty_returns_2tuple_success(self):
        from ai.model_clients import sambanova

        class FakeResponse:
            status_code = 200
            text = ('{"choices": [{"message": {"content": "42"}}], '
                    '"usage": {"completion_tokens": 3}}')

        with patch("ai.model_clients.sambanova.requests") as mock_req:
            mock_req.post.return_value = FakeResponse()
            mock_req.exceptions = __import__("requests").exceptions
            result = sambanova._ask_sambanova_model_async("hi", 0, "Model", max_tokens=8)
            content, tokens, _is_error, _cut, _prompt = async_to_sync_runner(result)
        self.assertEqual(content, "42")
        self.assertEqual(tokens, 3)

    def test_groq_empty_returns_error_3tuple(self):
        from ai.model_clients import groq

        class FakeResponse:
            status_code = 200
            text = '{"choices": [{"message": {"content": ""}}], "usage": {"total_tokens": 0}}'
            headers = {}

            def json(self):
                import json as _json
                return _json.loads(self.text)

        async def fake_post(url, **kw):
            return FakeResponse()

        with patch("ai.model_clients.groq.GROQ_TOKEN", "tok"), \
                patch("ai.model_clients.groq.httpx.AsyncClient") as mock_cls:
            mock_client = MagicMock()
            mock_client.post = fake_post
            mock_client.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client.__aexit__ = AsyncMock(return_value=None)
            mock_cls.return_value = mock_client
            result = groq._ask_groq("groq-model", "hi", 0, model_key="Groq_Test")
            content, tokens, is_error, _cut, _prompt = async_to_sync_runner(result)
        self.assertTrue(is_error)
        self.assertEqual(tokens, 0)
        self.assertIn("пустой ответ", content.lower())
        self.assertIn("groq-model", content)

class SambanovaLoggerTests(SimpleTestCase):
    """sambanova.py must define a module-level logger — its absence made every
    SambaNova model FAIL health-check with `name 'logger' is not defined`."""

    def test_module_defines_logger(self):
        import logging as _logging
        from ai.model_clients import sambanova
        self.assertTrue(hasattr(sambanova, "logger"))
        self.assertIsInstance(sambanova.logger, _logging.Logger)
        # The functions referenced by the registry must import cleanly.
        # getattr, т.к. ask_* генерируются динамически (make_table_handlers)
        # и статический анализатор их не видит.
        self.assertTrue(callable(getattr(sambanova, "ask_DeepSeek_V3_2_async")))
        self.assertTrue(callable(getattr(sambanova, "ask_Gpt_oss_120b_async")))

class ModelSelectorBuildTests(SimpleTestCase):
    """Плоский селектор моделей: сортировка по качеству и дефолт по языку.

    «Часто используемые»/«Все модели»/«Экспериментальные» удалены: каталог —
    один список, OR_* равноправны (могут быть дефолтом).
    """

    @staticmethod
    def _model(key, title, avg=None, pct=None):
        item = {"key": key, "title": title, "capabilities": {}}
        if avg is not None:
            item["avg_seconds"] = avg
        if pct is not None:
            item["percent_solved"] = pct
        return item

    def test_empty_list(self):
        from ai.views import _build_model_selector
        self.assertEqual(_build_model_selector([], None), ([], ""))

    def test_global_sort_by_quality_and_default(self):
        """score = 0.5*(1-avg/max_avg)+0.5*(pct/100); без данных — в конце."""
        from ai.views import _build_model_selector
        models = [
            self._model("Slow", "Slow", avg=8.0, pct=100.0),
            self._model("Fast", "Fast", avg=1.0, pct=100.0),
            self._model("Mixed", "Mixed", avg=4.0, pct=0.0),
            self._model("Zeta", "Zeta"),
            self._model("Alpha", "Alpha"),
        ]
        flat, default_key = _build_model_selector(models, None)
        self.assertEqual(
            [m["key"] for m in flat], ["Fast", "Slow", "Mixed", "Alpha", "Zeta"])
        self.assertEqual(default_key, "Fast")
        self.assertIsNot(flat, models, "входной список не мутируется")

    def test_tie_break_by_title(self):
        from ai.views import _build_model_selector
        models = [
            self._model("K2", "Beta", avg=1.0, pct=50.0),
            self._model("K1", "Alpha", avg=1.0, pct=50.0),
        ]
        flat, _ = _build_model_selector(models, None)
        self.assertEqual([m["key"] for m in flat], ["K1", "K2"])

    def test_language_stats_override_global(self):
        """Есть статистика языка — порядок и дефолт считаются по ней."""
        from ai.views import _build_model_selector
        models = [
            self._model("Fast", "Fast", avg=1.0, pct=100.0),
            self._model("Slow", "Slow", avg=8.0, pct=0.0),
            self._model("Zeta", "Zeta"),
        ]
        scoped = {
            "Slow": {"avg_seconds": 1.0, "percent_solved": 100.0},
            "Fast": {"avg_seconds": 9.0, "percent_solved": 0.0},
        }
        with patch("ai.services.model_stats.get_model_stats_map", return_value=scoped):
            flat, default_key = _build_model_selector(models, 2)
        self.assertEqual([m["key"] for m in flat], ["Slow", "Fast", "Zeta"])
        self.assertEqual(default_key, "Slow")

    def test_empty_language_stats_fall_back_to_global(self):
        """Нет данных по языку → глобальный агрегат (цифры клиент скроет)."""
        from ai.views import _build_model_selector
        models = [
            self._model("Fast", "Fast", avg=1.0, pct=100.0),
            self._model("Slow", "Slow", avg=8.0, pct=0.0),
        ]
        empty = {
            "Fast": {"avg_seconds": None, "percent_solved": None},
            "Slow": {"avg_seconds": None, "percent_solved": None},
        }
        with patch("ai.services.model_stats.get_model_stats_map", return_value=empty):
            flat, default_key = _build_model_selector(models, 7)
        self.assertEqual([m["key"] for m in flat], ["Fast", "Slow"])
        self.assertEqual(default_key, "Fast")

    def test_openrouter_can_be_default(self):
        """OR_* — обычная модель каталога (не «экспериментальная»)."""
        from ai.views import _build_model_selector
        models = [
            self._model("Web_DeepSeek", "Web DeepSeek", avg=8.0, pct=0.0),
            self._model("OR_Best", "OR Best", avg=1.0, pct=100.0),
        ]
        flat, default_key = _build_model_selector(models, None)
        self.assertEqual([m["key"] for m in flat], ["OR_Best", "Web_DeepSeek"])
        self.assertEqual(default_key, "OR_Best")

    def test_default_fallback_without_any_stats(self):
        """Без статистики вовсе — DEFAULT_MODEL_KEY, иначе первая по алфавиту."""
        from ai.views import _build_model_selector
        from ai.model_clients.registry import DEFAULT_MODEL_KEY
        models = [
            self._model("Aaa", "Aaa"),
            self._model(DEFAULT_MODEL_KEY, "Gemma"),
            self._model("Zzz", "Zzz"),
        ]
        flat, default_key = _build_model_selector(models, None)
        self.assertEqual(default_key, DEFAULT_MODEL_KEY)
        # Без данных порядок — по алфавиту; дефолт задаёт только selected.
        self.assertEqual([m["key"] for m in flat],
                         ["Aaa", DEFAULT_MODEL_KEY, "Zzz"])
        flat, default_key = _build_model_selector(models[:1] + models[2:], None)
        self.assertEqual(default_key, "Aaa")
        self.assertEqual(flat[0]["key"], "Aaa")

    # --- _render_ai_page: язык из ai_state применяется только на задачных
    # страницах (чат и «Мои AI-модели» — глобальный дефолт).

    def setUp(self):
        self.factory = RequestFactory()
        for target, kwargs in (
            ("ai.views.can_access_admin", {"return_value": False}),
            ("ai.views.is_prompt_developer_user", {"return_value": False}),
            ("ai.views._has_page_access", {"return_value": True}),
            ("ai.views.AIAppSettings.get_solo",
             {"return_value": SimpleNamespace(is_enabled=True)}),
        ):
            patcher = patch(target, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _render_with_cookie(self, active_page, template, prog_lng=None):
        from ai.views import _render_ai_page
        models_data = [
            self._model("Fast", "Fast", avg=1.0, pct=100.0),
            self._model("Slow", "Slow", avg=8.0, pct=0.0),
        ]
        request = self.factory.get("/ai/chat/")
        request.user = SimpleNamespace(
            is_authenticated=True, is_active=True, username="sort-user", pk=1,
        )
        request.session = {}
        request.user_info = {"userId": "sort-user"}
        cookies = {"userId": "sort-user"}
        if prog_lng is not None:
            import json
            cookies["ai_state"] = json.dumps({"progLng": str(prog_lng)})
        request.COOKIES = cookies
        scoped = {
            "Slow": {"avg_seconds": 1.0, "percent_solved": 100.0},
            "Fast": {"avg_seconds": 9.0, "percent_solved": 0.0},
        }
        with patch("ai.views.get_available_model_options", return_value=models_data), \
                patch("ai.services.model_stats.get_model_stats_map",
                      return_value=scoped) as stats_mock, \
                patch("ai.views.render",
                      return_value=HttpResponse("ok")) as render_mock:
            _render_ai_page(request, template, active_page=active_page)
        return render_mock.call_args[0][2], stats_mock

    def test_chat_ignores_saved_language_for_default(self):
        context, stats_mock = self._render_with_cookie(
            "chat", "ai/chat.html", prog_lng=5)
        stats_mock.assert_not_called()
        self.assertEqual(context["default_model_key"], "Fast")
        self.assertNotIn("favorite_models", context)
        self.assertNotIn("other_models", context)
        self.assertNotIn("experimental_models", context)

    def test_solve_uses_saved_language_stats_for_default(self):
        context, stats_mock = self._render_with_cookie(
            "solve", "ai/decide-task.html", prog_lng=5)
        stats_mock.assert_called_once()
        self.assertEqual(context["default_model_key"], "Slow")
        self.assertEqual(
            [m["key"] for m in context["available_models"]], ["Slow", "Fast"])

    def test_find_error_uses_saved_language_stats_for_default(self):
        context, stats_mock = self._render_with_cookie(
            "find_error", "ai/find-error.html", prog_lng="7")
        stats_mock.assert_called_once()
        self.assertEqual(context["default_model_key"], "Slow")

    def test_selector_context_separates_user_model_options_from_panel_rows(self):
        """base_chat.html читает ``user_models_options``: строки таблицы панели
        (ключ ``user_models``) не должны попадать в optgroup — у них нет
        ``key``, и option рендерился с пустым value."""
        context, _ = self._render_with_cookie("chat", "ai/chat.html")
        self.assertIn("user_models_options", context)
        self.assertNotIn("user_models", context)

class ShortModelTitleTests(SimpleTestCase):
    """short_model_title/short_model_titles: точные примеры пользователя
    («Ollama GLM 5.2» → «OG5.2», «Ollama GPT-OSS 120B» → «GPTO120») имеют
    приоритет; без коллизий алгоритм детерминирован, при коллизии мапа
    уникальна."""

    def test_user_examples_take_precedence(self):
        from ai.model_clients.registry import SHORT_MODEL_TITLE_OVERRIDES, short_model_title
        self.assertEqual(short_model_title("Ollama GLM 5.2"), "OG5.2")
        self.assertEqual(short_model_title("Ollama GPT-OSS 120B"), "GPTO120")
        self.assertIn("Ollama GLM 5.2", SHORT_MODEL_TITLE_OVERRIDES)

    def test_algorithm_shape(self):
        from ai.model_clients.registry import short_model_title
        # Провайдер-токен → аббревиатура, буквенные → первая буква,
        # числа → целиком (включая дробные).
        self.assertEqual(short_model_title("Ollama Qwen 3 32B"), "OQ332B")
        self.assertEqual(short_model_title("Web DeepSeek"), "WD")

    def test_titles_map_unique_and_total(self):
        from ai.model_clients.registry import short_model_titles
        titles = ["Ollama GLM 5.2", "Ollama GLM 5", "Web DeepSeek"]
        mapping = short_model_titles(titles)
        self.assertEqual(set(mapping), set(titles))
        self.assertEqual(len(set(mapping.values())), len(titles))
        # Дубликат названия не перетирает сокращение следующим вариантом
        # (одна модель встречается в результатах на каждую задачу).
        mapping = short_model_titles(titles + ["Ollama GLM 5.2"])
        self.assertEqual(mapping["Ollama GLM 5.2"], "OG5.2")

class ModelStatsPopupRenderingTests(SimpleTestCase):
    """Статистика моделей в popup-селекторе: отдельные колонки-ячейки,
    сортировка только каталога (data-model-row="catalog") и показ цифр
    исключительно через displayStatsForOption (скоуп языка/темы)."""

    def _read(self, *parts):
        from pathlib import Path
        root = Path(__file__).resolve().parent.parent.parent
        return root.joinpath(*parts).read_text(encoding="utf-8")

    def test_popup_rows_have_empty_stat_cells(self):
        tpl = self._read("ai", "templates", "ai", "_top_panel.html")
        self.assertIn('data-model-row="catalog"', tpl)
        self.assertIn('data-model-row="user"', tpl)
        self.assertIn('data-model-stat="percent"', tpl)
        self.assertIn('data-model-stat="seconds"', tpl)
        # Значения рисует JS по фактическому скоупу, не серверный шаблон.
        self.assertIn(
            '<span class="model-select-popup-stat model-stat-percent" data-model-stat="percent"></span>',
            tpl,
        )
        self.assertNotIn('id="select"', tpl)

    def test_columns_hidden_without_scope_data(self):
        css = self._read("static", "admin", "css", "ai.css")
        self.assertIn(".model-select-popup-models:not(.has-stat-percent) .model-stat-percent", css)
        self.assertIn(".model-select-popup-models:not(.has-stat-seconds) .model-stat-seconds", css)
        self.assertIn(".model-select-popup-models.has-stat-percent.has-stat-seconds .model-select-popup-row", css)

    def test_render_uses_scope_display_not_global_attrs(self):
        src = self._read("static", "admin", "js", "ai-common.js")
        self.assertIn("function renderModelStats()", src)
        self.assertIn("displayStatsForOption(input)", src)
        self.assertIn("classList.toggle('has-stat-percent', hasPercent)", src)
        self.assertIn("classList.toggle('has-stat-seconds', hasSeconds)", src)
        # Старые пиксельные суффиксы удалены вместе с #select.
        self.assertNotIn("padStatPx", src)
        self.assertNotIn("function stripModelOptionSuffixes", src)

    def test_sort_and_select_only_catalog_rows(self):
        src = self._read("static", "admin", "js", "ai-common.js")
        self.assertIn("function modelCatalogRows()", src)
        self.assertIn('[data-model-row="catalog"]', src)
        self.assertIn("root.querySelector('[data-model-row=\"user\"]')", src)
        self.assertIn("function sortModelOptionsByStats()", src)
        self.assertIn("function selectBestModelForScope()", src)
        self.assertIn("bestInput.checked = true", src)
        self.assertNotIn("getElementById('select')", src)

class AIModelStatsTests(TestCase):
    """record_batch_solve_stats: пара пишется в ОБЕ скоуп-строки — тему и
    всегда языковую (тема NULL); темы нет — только языковая; языка нет —
    пару не пишем. Семантика _per_bucket (total = solved+failed, skipped не
    считается; durations только не-skipped) и race-safe upsert. Читатель
    get_model_stats_map берёт РОВНО один скоуп; без языка/темы — ОБЩИЕ данные
    по всем темам и языкам (SQL-агрегат scoped-строк), легаси-строки (NULL/NULL)
    в агрегат не попадают."""

    def setUp(self):
        from ai.models import ProgrammingLanguage, Topic
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Массивы", programming_language=self.lang)
        self.other_lang = ProgrammingLanguage.objects.create(language_name="Python")
        self.other_topic = Topic.objects.create(topic_name_ru="Строки", programming_language=self.other_lang)

    @staticmethod
    def _pair(key, verdict, duration, lang_id, topic_id, title="M"):
        return {
            "model_key": key, "model_title": title, "verdict": verdict,
            "duration": duration,
            "programming_language_id": lang_id, "topic_id": topic_id,
        }

    def test_pair_writes_topic_and_language_rows(self):
        from ai.models import AIModelStats
        from ai.services.model_stats import record_batch_solve_stats
        record_batch_solve_stats([self._pair("K1", "solved", 2.0, self.lang.pk, self.topic.pk)])
        topic_row = AIModelStats.objects.get(
            model_key="K1", programming_language_id=self.lang.pk, topic_id=self.topic.pk)
        lang_row = AIModelStats.objects.get(
            model_key="K1", programming_language_id=self.lang.pk, topic__isnull=True)
        for row in (topic_row, lang_row):
            self.assertEqual((row.solved_count, row.total_count), (1, 1))
            self.assertEqual((row.duration_count, row.duration_sum), (1, 2.0))
        self.assertEqual(AIModelStats.objects.count(), 2)

    def test_topic_none_only_language_row(self):
        from ai.models import AIModelStats
        from ai.services.model_stats import record_batch_solve_stats
        record_batch_solve_stats([self._pair("K1", "failed", 4.0, self.lang.pk, None)])
        self.assertEqual(AIModelStats.objects.count(), 1)
        row = AIModelStats.objects.get(model_key="K1")
        self.assertIsNone(row.topic_id)
        self.assertEqual((row.solved_count, row.total_count), (0, 1))

    def test_no_language_not_recorded(self):
        """Без языка пару не пишем (не пачкаем легаси-глобальный скоуп)."""
        from ai.models import AIModelStats
        from ai.services.model_stats import record_batch_solve_stats
        record_batch_solve_stats([self._pair("K1", "solved", 2.0, None, self.topic.pk)])
        record_batch_solve_stats([self._pair("K1", "solved", 2.0, None, None)])
        self.assertEqual(AIModelStats.objects.count(), 0)

    def test_foreign_language_topic_dropped(self):
        """Тема пер-языковая: чужая тема хуже отсутствующей — пишем только
        языковую строку (легаси-поведение ensure_task)."""
        from ai.models import AIModelStats
        from ai.services.model_stats import record_batch_solve_stats
        record_batch_solve_stats([self._pair("K1", "solved", 2.0, self.lang.pk, self.other_topic.pk)])
        self.assertEqual(AIModelStats.objects.count(), 1)
        self.assertEqual(AIModelStats.objects.get(model_key="K1").topic_id, None)

    def test_accumulates_and_computes_stats(self):
        from ai.services.model_stats import get_model_stats_map, record_batch_solve_stats
        record_batch_solve_stats([
            self._pair("K1", "solved", 2.0, self.lang.pk, self.topic.pk),
            self._pair("K1", "failed", 4.0, self.lang.pk, self.topic.pk),
            self._pair("K2", "solved", 1.0, self.lang.pk, self.topic.pk),
        ])
        # Точный скоуп и языковой скоуп дают одинаковые числа (языковая строка
        # — зеркало темы).
        self.assertEqual(
            get_model_stats_map(["K1", "K2", "K3"], language_id=self.lang.pk, topic_id=self.topic.pk),
            {
                "K1": {"avg_seconds": 3.0, "percent_solved": 50.0},
                "K2": {"avg_seconds": 1.0, "percent_solved": 100.0},
            },
        )
        lang_stats = get_model_stats_map(["K1", "K2"], language_id=self.lang.pk)
        self.assertEqual(lang_stats["K1"]["avg_seconds"], 3.0)
        self.assertEqual(lang_stats["K2"]["percent_solved"], 100.0)
        self.assertNotIn("K3", lang_stats)

        # Второй прогон инкрементирует (не перетирает) ОБЕ строки.
        record_batch_solve_stats([self._pair("K1", "solved", 6.0, self.lang.pk, self.topic.pk)])
        stats = get_model_stats_map(["K1"], language_id=self.lang.pk, topic_id=self.topic.pk)
        self.assertEqual(stats["K1"], {"avg_seconds": 4.0, "percent_solved": 66.7})
        lang_stats = get_model_stats_map(["K1"], language_id=self.lang.pk)
        self.assertEqual(lang_stats["K1"], {"avg_seconds": 4.0, "percent_solved": 66.7})

    def test_skipped_semantics_matches_per_bucket(self):
        from ai.models import AIModelStats
        from ai.services.model_stats import get_model_stats_map, record_batch_solve_stats
        record_batch_solve_stats([
            self._pair("K1", "skipped", 1.0, self.lang.pk, self.topic.pk),
            self._pair("K1", "failed", 3.0, self.lang.pk, self.topic.pk),
        ])
        stats = get_model_stats_map(["K1"], language_id=self.lang.pk, topic_id=self.topic.pk)
        # skipped не в total и не в avg; его duration не портит среднее.
        self.assertEqual(stats["K1"], {"avg_seconds": 3.0, "percent_solved": 0.0})
        row = AIModelStats.objects.get(
            model_key="K1", programming_language_id=self.lang.pk, topic_id=self.topic.pk)
        self.assertEqual((row.total_count, row.duration_count), (1, 1))

    def test_scoped_map_isolation(self):
        """Карта читает РОВНО один скоуп: тема ≠ язык ≠ глобальный агрегат
        (иначе строки разных скоупов в ключе model_key перезаписывали бы друг
        друга). Глобальный агрегат — только языковые строки: строки темы —
        зеркала, их нельзя суммировать (иначе пары считаются дважды)."""
        from ai.models import AIModelStats
        from ai.services.model_stats import get_model_stats_map
        AIModelStats.objects.create(
            model_key="K1", solved_count=1, total_count=4, duration_count=1,
            duration_sum=8.0, programming_language=self.lang, topic=self.topic)
        AIModelStats.objects.create(
            model_key="K1", solved_count=2, total_count=2, duration_count=2,
            duration_sum=2.0, programming_language=self.lang, topic=None)
        AIModelStats.objects.create(
            model_key="K2", solved_count=1, total_count=1, duration_count=1,
            duration_sum=2.0)  # легаси (NULL, NULL)
        topic_stats = get_model_stats_map(["K1", "K2"], language_id=self.lang.pk, topic_id=self.topic.pk)
        self.assertEqual(topic_stats["K1"], {"avg_seconds": 8.0, "percent_solved": 25.0})
        self.assertNotIn("K2", topic_stats)
        lang_stats = get_model_stats_map(["K1"], language_id=self.lang.pk)
        self.assertEqual(lang_stats["K1"], {"avg_seconds": 1.0, "percent_solved": 100.0})
        # Без скоупа — языковые строки (по одному приращению на пару):
        # строка темы K1 (1 из 4) не приплюсовывается, глобус = языковая строка.
        global_stats = get_model_stats_map(["K1", "K2"])
        self.assertEqual(global_stats["K1"], {"avg_seconds": 1.0, "percent_solved": 100.0})
        self.assertNotIn("K2", global_stats)  # легаси-строка (NULL, NULL) в агрегат не попадает

    def test_global_aggregate_does_not_double_count(self):
        """Глобальный агрегат (без скоупа) суммирует ТОЛЬКО языковые строки:
        каждая пара пишет и строку темы, и языковую — их сумма удвоила бы пары."""
        from ai.services.model_stats import get_model_stats_map, record_batch_solve_stats
        record_batch_solve_stats([
            self._pair("K1", "solved", 2.0, self.lang.pk, self.topic.pk),
            self._pair("K1", "failed", 4.0, self.lang.pk, self.topic.pk),
            self._pair("K1", "solved", 3.0, self.other_lang.pk, None),
        ])
        # Пары по языкам: Pascal — 1 из 2 решено, замеры 2с и 4с; Python —
        # 1 из 1, 3с. Итог по языковым строкам: 2 из 3 = 66.7%, avg = 9/3 = 3.0.
        # С удвоением строк темы было бы 3 из 4 = 75% (avg не изменился бы).
        self.assertEqual(
            get_model_stats_map(["K1"]),
            {"K1": {"avg_seconds": 3.0, "percent_solved": 66.7}},
        )

    def test_available_model_options_enriched_with_stats(self):
        """get_available_model_options обогащает data-атрибуты глобальным
        агрегатом (языковые строки) до cache.set — Redis-копии не мутируем;
        легаси-строка (NULL/NULL) не читается."""
        from django.core.cache import cache
        from ai.models import AIModelAvailability, AIModelStats
        from ai.services.model_health import get_available_model_options, get_health_window_date, MODEL_CATALOG_KEYS
        if not MODEL_CATALOG_KEYS:
            self.skipTest("No models in registry")
        key = MODEL_CATALOG_KEYS[0]
        AIModelStats.objects.create(
            model_key=key, solved_count=2, total_count=2,
            duration_count=2, duration_sum=10.0,
            programming_language=self.lang, topic=None)  # языковая строка
        AIModelStats.objects.create(
            model_key=key, solved_count=0, total_count=1,
            duration_count=1, duration_sum=99.0)  # легаси (NULL, NULL) — игнор
        AIModelAvailability.objects.create(
            model_key=key, model_title=key, is_available=True,
            window_date=get_health_window_date(), last_message="ok",
        )
        cache.clear()
        options = get_available_model_options()
        opt = next(o for o in options if o["key"] == key)
        self.assertEqual(opt["avg_seconds"], 5.0)
        self.assertEqual(opt["percent_solved"], 100.0)

    def test_solution_cache_writes_scoped_rows(self):
        """record_result (кэш решённых задач) пишет пару в скоуп TaskSolution:
        тема (topic_id) + языковая строка; решение без языка не пишется."""
        from ai.models import AIModelStats, TaskSolution
        from ai.services.solution_cache import record_result
        TaskSolution.objects.create(
            queue_id=900001, code="int main() { return 0; }",
            model_key="K1", model_title="M",
            programming_language_id=self.lang.pk, topic_id=self.topic.pk,
            task_node_id=42,
        )
        solution, verdict, solved = record_result(900001, "Все тесты пройдены")
        self.assertTrue(solved)
        self.assertEqual(verdict, "solved")
        self.assertEqual(
            AIModelStats.objects.filter(model_key="K1").count(), 2)
        topic_row = AIModelStats.objects.get(
            model_key="K1", programming_language_id=self.lang.pk,
            topic_id=self.topic.pk)
        self.assertEqual(topic_row.total_count, 1)
        AIModelStats.objects.all().delete()
        # Решение без языка — пара не пишется (как в batch-прогоне).
        TaskSolution.objects.create(
            queue_id=900002, code="int main() { return 0; }",
            model_key="K1", model_title="M",
            task_node_id=43, programming_language_id=None, topic_id=None,
        )
        record_result(900002, "Все тесты пройдены")
        self.assertEqual(AIModelStats.objects.count(), 0)

class ModelStatsApiTests(TestCase):
    """GET /ai/api/model-stats/?progLng=&topic= — скоуп-отдача для суффиксов
    задачных страниц: тема+язык — точные числа темы, только язык — общие
    данные по темам языка, без обоих — общие по ВСЕМ темам и языкам (агрегат);
    битый progLng/topic = отсутствие параметра; доступ — как у /ai/api/problem-data/."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="stats-api", password="x", email="sa@t.com",
        )
        from ai.services.model_health import MODEL_CATALOG_KEYS
        if not MODEL_CATALOG_KEYS:
            self.skipTest("No models in registry")
        self.model_key = MODEL_CATALOG_KEYS[0]
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang)

    def _request(self, params):
        from ai.views import get_model_stats_view
        request = self.factory.get("/ai/api/model-stats/", params)
        request.user = self.superuser
        request.session = {}
        request.user_info = {"userId": "77"}
        return get_model_stats_view(request)

    def _record(self, verdict, duration, topic_id):
        from ai.services.model_stats import record_batch_solve_stats
        record_batch_solve_stats([{
            "model_key": self.model_key, "model_title": "M", "verdict": verdict,
            "duration": duration,
            "programming_language_id": self.lang.pk, "topic_id": topic_id,
        }])

    def test_topic_scope(self):
        self._record("solved", 2.0, self.topic.pk)
        data = json.loads(self._request({"progLng": str(self.lang.pk), "topic": str(self.topic.pk)}).content)
        self.assertTrue(data["success"])
        self.assertEqual(data["stats"][self.model_key]["percent_solved"], 100.0)
        self.assertEqual(data["stats"][self.model_key]["avg_seconds"], 2.0)

    def test_language_scope_without_topic(self):
        self._record("failed", 4.0, None)
        data = json.loads(self._request({"progLng": str(self.lang.pk)}).content)
        self.assertEqual(data["stats"][self.model_key]["percent_solved"], 0.0)

    def test_global_aggregate_when_requested_without_scope(self):
        """Без языка/темы — ОБЩИЕ данные по всем языкам: взвешенная сумма
        языковых строк модели; легаси-строки (NULL, NULL) и строки тем в
        агрегат не попадают; битый progLng по-прежнему пусто."""
        self._record("solved", 2.0, None)
        stats = json.loads(self._request({}).content)["stats"]
        self.assertEqual(
            stats[self.model_key], {"avg_seconds": 2.0, "percent_solved": 100.0})
        # Легаси-строка не влияет на агрегат:
        from ai.models import AIModelStats as AMS
        AMS.objects.create(
            model_key=self.model_key, solved_count=5, total_count=5,
            duration_count=1, duration_sum=9.0)
        stats = json.loads(self._request({}).content)["stats"]
        self.assertEqual(
            stats[self.model_key], {"avg_seconds": 2.0, "percent_solved": 100.0})
        # Вторая запись суммируется взвешенно: (2+4)/2 = 3.0; 1 из 2 = 50%.
        self._record("failed", 4.0, None)
        stats = json.loads(self._request({}).content)["stats"]
        self.assertEqual(
            stats[self.model_key], {"avg_seconds": 3.0, "percent_solved": 50.0})
        # Битый progLng = отсутствие параметра → тот же общий скоуп.
        self.assertEqual(
            json.loads(self._request({"progLng": "abc"}).content)["stats"],
            json.loads(self._request({}).content)["stats"],
        )

    def test_global_aggregate_spans_languages_and_topics(self):
        """Общий скоуп суммирует языковые строки ВСЕХ языков модели
        (взвешенно), а не только последний записанный язык."""
        other_lang = ProgrammingLanguage.objects.create(language_name="Python")
        self._record("solved", 2.0, None)                       # Pascal-языковая
        self._record("failed", 4.0, None)                       # Pascal-языковая
        from ai.services.model_stats import record_batch_solve_stats
        record_batch_solve_stats([{
            "model_key": self.model_key, "model_title": "M", "verdict": "solved",
            "duration": 1.0, "programming_language_id": other_lang.pk,
            "topic_id": None,
        }])
        # (2+4+1)/3 = 2.3; решено 2 из 3 = 66.7.
        stats = json.loads(self._request({}).content)["stats"]
        self.assertEqual(
            stats[self.model_key], {"avg_seconds": 2.3, "percent_solved": 66.7})

    def test_global_aggregate_ignores_topic_mirror_rows(self):
        """Пара с темой пишет и строку темы, и языковую. Глобальный агрегат
        читает только языковые — иначе пары считались бы дважды."""
        from ai.models import AIModelStats
        AIModelStats.objects.create(
            model_key=self.model_key, solved_count=1, total_count=2,
            duration_count=2, duration_sum=6.0,
            programming_language=self.lang, topic=None)
        AIModelStats.objects.create(
            model_key=self.model_key, solved_count=10, total_count=10,
            duration_count=10, duration_sum=10.0,
            programming_language=self.lang, topic=self.topic)
        stats = json.loads(self._request({}).content)["stats"]
        # Только языковая строка: 1 из 2 = 50%, avg = 6/2 = 3.0.
        # С суммированием строки темы было бы 11 из 12 = 91.7%, avg = 1.3.
        self.assertEqual(
            stats[self.model_key], {"avg_seconds": 3.0, "percent_solved": 50.0})

    def test_no_rows_for_scope(self):
        self._record("solved", 2.0, self.topic.pk)
        other_topic = Topic.objects.create(
            topic_name_ru="Строки", programming_language=self.lang)
        data = json.loads(
            self._request({"progLng": str(self.lang.pk), "topic": str(other_topic.pk)}).content)
        self.assertEqual(data["success"], True)
        self.assertEqual(data["stats"], {})  # нет строк скоупа → «ничего»

    def test_requires_page_access(self):
        from ai.views import get_model_stats_view
        request = self.factory.get("/ai/api/model-stats/")
        request.user = self.superuser
        request.session = {}
        # Нет user_info и внешних id → 403 (как у problem-data); dev-bypass
        # глушим явно — views.py держит СВОЮ ссылку на _dev_bypass_enabled.
        with patch("ai.views._dev_bypass_enabled", return_value=False):
            with patch("ai.views.get_external_user_id_from_request", return_value=""):
                self.assertEqual(get_model_stats_view(request).status_code, 403)

class AvailableModelOptionsCacheTests(TestCase):
    """Tests for get_available_model_options caching + AIModelAvailability signal.

    Непустой результат кешируется на 30 c; пустой — нет (чтобы self-heal в
    _render_ai_page продолжал срабатывать). Инвалидация — сигналом
    post_save/post_delete на AIModelAvailability.
    """

    def setUp(self):
        from django.core.cache import cache
        from ai.models import AIModelAvailability
        cache.clear()
        AIModelAvailability.objects.all().delete()

    def _make_row(self, key, window_date):
        from ai.models import AIModelAvailability
        return AIModelAvailability.objects.create(
            model_key=key, model_title=key, is_available=True,
            window_date=window_date, last_message="ok",
        )

    def test_caches_nonempty_result(self):
        from ai.services.model_health import (
            get_available_model_options, get_health_window_date, MODEL_CATALOG_KEYS,
        )
        from django.core.cache import cache
        if not MODEL_CATALOG_KEYS:
            self.skipTest("No models in registry")
        window_date = get_health_window_date()
        key = MODEL_CATALOG_KEYS[0]
        self._make_row(key, window_date)
        cache.clear()  # create triggered the invalidation signal; be explicit

        result1 = get_available_model_options()
        self.assertEqual([m["key"] for m in result1], [key])

        # Second call served from cache → no DB queries.
        with self.assertNumQueries(0):
            result2 = get_available_model_options()
        self.assertEqual(result2, result1)

    def test_empty_result_not_cached(self):
        """Empty window → [] is NOT cached, so self-heal in _render_ai_page still fires."""
        from ai.services.model_health import get_available_model_options
        from ai.core.constants import AI_CACHE_KEY_PREFIX
        from django.core.cache import cache
        cache.clear()
        result = get_available_model_options()
        self.assertEqual(result, [])
        self.assertIsNone(cache.get(f"{AI_CACHE_KEY_PREFIX}:available_models"))

    def test_signal_invalidates_on_new_row(self):
        from ai.services.model_health import (
            get_available_model_options, get_health_window_date, MODEL_CATALOG_KEYS,
        )
        from django.core.cache import cache
        if len(MODEL_CATALOG_KEYS) < 2:
            self.skipTest("Need at least 2 models in registry")
        window_date = get_health_window_date()
        key_a, key_b = MODEL_CATALOG_KEYS[0], MODEL_CATALOG_KEYS[1]
        self._make_row(key_a, window_date)
        cache.clear()
        result1 = get_available_model_options()
        self.assertEqual([m["key"] for m in result1], [key_a])

        # Adding a second available model triggers post_save → cache invalidated.
        self._make_row(key_b, window_date)
        result2 = get_available_model_options()
        self.assertEqual({m["key"] for m in result2}, {key_a, key_b})

class ModelStatusCapabilityBadgeTests(SimpleTestCase):
    """Три состояния бейджа способности («Состояние моделей»): зелёный —
    способность есть у модели И реализована в приложении; зелёный
    зачёркнутый — есть у модели, но не реализована; серый зачёркнутый —
    у модели нет. Доступность модели на бейдж не влияет."""

    def test_badge_states(self):
        from ai.admin.model_status import _capability_badge

        self.assertEqual(_capability_badge(True, True)["class"], "cap-on")
        self.assertEqual(_capability_badge(True, False)["class"], "cap-on cap-unimplemented")
        self.assertEqual(_capability_badge(False, True)["class"], "cap-off")
        self.assertEqual(_capability_badge(False, False)["class"], "cap-off")
        for badge in (
            _capability_badge(True, True),
            _capability_badge(True, False),
            _capability_badge(False, True),
        ):
            self.assertTrue(badge["title"])

    def test_rows_get_cap_classes(self):
        from ai.admin.model_status import _with_capability_badges

        rows = _with_capability_badges([
            {
                "key": "A",
                "capabilities": {"text": True, "vision": True, "reasoning": True},
                "is_active": False,
            },
        ])
        caps = rows[0]["cap_classes"]
        # Все три способности реализованы в приложении (vision — приём
        # изображений, ai/services/file_upload.py), поэтому все бейджи зелёные.
        # is_active на классы не влияет.
        self.assertEqual(caps["text"]["class"], "cap-on")
        self.assertEqual(caps["vision"]["class"], "cap-on")
        self.assertEqual(caps["reasoning"]["class"], "cap-on")

    def test_api_serializer_passes_cap_classes(self):
        from ai.admin.model_status import _serialize_model_status_rows_for_api

        payload = _serialize_model_status_rows_for_api([
            {
                "key": "A",
                "capabilities": {"text": True, "vision": True},
                "is_active": True,
                "cap_classes": {
                    "text": {"class": "cap-on", "title": "t"},
                    "vision": {"class": "cap-off", "title": "u"},
                    "reasoning": {"class": "cap-off", "title": "u"},
                },
            },
        ])[0]
        self.assertEqual(payload["cap_classes"]["text"]["class"], "cap-on")
        self.assertEqual(payload["cap_classes"]["vision"]["class"], "cap-off")

    def test_template_and_css_use_three_states(self):
        """Разметка бейджа — из cap_classes (сервер), CSS — с классом
        зачёркивания для «есть у модели, но не реализовано»."""
        from django.template.loader import get_template
        from pathlib import Path

        src = get_template("admin/ai/model_status.html").template.source
        self.assertIn("row.cap_classes.text.class", src)
        self.assertIn("row.cap_classes.vision.class", src)
        self.assertIn("row.cap_classes.reasoning.class", src)
        css = (
            Path(__file__).resolve().parent.parent.parent
            / "static" / "admin" / "ai" / "model_status" / "index.css"
        ).read_text(encoding="utf-8")
        self.assertIn(".cap-unimplemented", css)
        self.assertIn("text-decoration: line-through", css)

    def test_ollama_capabilities_match_docs(self):
        """Возможности Ollama-моделей — по их страницам в библиотеке Ollama.

        Vision+thinking: glm-5.3-flash, deepseek-v4.1-flash, gemma4,
        kimi-k2.7-code, kimi-k2.6, minimax-m3.1-flash. Thinking без vision:
        glm-5.2, deepseek-v4-pro, nemotron-3-super, gpt-oss 20b/120b, beam
        (Reflection, «Text in, text out»). Clef сюда не входит — это
        decision-модель (System One API), а не чат: /api/chat её не обслуживает.
        """
        from ai.model_clients.registry import registry, IMPLEMENTED_CAPABILITIES

        vision_and_thinking = {
            "Ollama_Glm_5_3_Flash_Cloud",
            "Ollama_DeepSeek_V4_1_Flash_Cloud",
            "Ollama_Gemma_4_Cloud",
            "Ollama_Kimi_K2_7_Code_Cloud",
            "Ollama_Kimi_K2_6_Cloud",
            "Ollama_MiniMax_M3_1_Flash_Cloud",
        }
        thinking_only = {
            "Ollama_Glm_5_2_Cloud",
            "Ollama_DeepSeek_V4_Pro_Cloud",
            "Ollama_Nemotron_3_Super_Cloud",
            "Ollama_Gpt_Oss_20B_Cloud",
            "Ollama_Gpt_Oss_120B_Cloud",
            "Ollama_Beam_Cloud",
        }
        for key in vision_and_thinking:
            caps = registry.capabilities(key)
            self.assertTrue(caps["vision"], key)
            self.assertTrue(caps["reasoning"], key)
        for key in thinking_only:
            caps = registry.capabilities(key)
            self.assertFalse(caps["vision"], key)
            self.assertTrue(caps["reasoning"], key)
        # Все три способности реализованы в приложении: vision — приём
        # изображений (ai/services/file_upload.py), text — чат, reasoning — think.
        self.assertTrue(IMPLEMENTED_CAPABILITIES["text"])
        self.assertTrue(IMPLEMENTED_CAPABILITIES["vision"])
        self.assertTrue(IMPLEMENTED_CAPABILITIES["reasoning"])

class ModelStatusBillingTests(TestCase):
    """Тариф «платная/бесплатная» — ТОЛЬКО админская «Состояние моделей».

    Провайдер определяется по хвосту ``handler.__module__``; в пользовательский
    селектор и ARM-опции поле не попадает.
    """

    def test_registry_billing_by_provider(self):
        from ai.model_clients.registry import registry

        expected = {
            "Web_DeepSeek": "free",
            "Web_Kimi": "free",
            "OR_Nemotron_Nano_12B_VL": "free",
            # Ollama — платный провайдер.
            "Ollama_Gemma_4_Cloud": "paid",
        }
        for key, billing in expected.items():
            self.assertEqual(registry.billing(key), billing, msg=key)
        self.assertEqual(registry.billing("No_Such_Model"), "")

    def test_status_rows_carry_billing_labels(self):
        from ai.services.model_health import get_model_status_rows

        rows = {row["key"]: row for row in get_model_status_rows()}
        self.assertEqual(rows["Web_DeepSeek"]["billing"], "free")
        self.assertEqual(rows["Web_DeepSeek"]["billing_label"], "Бесплатная")
        self.assertEqual(rows["Ollama_Gemma_4_Cloud"]["billing"], "paid")
        self.assertEqual(rows["Ollama_Gemma_4_Cloud"]["billing_label"], "Платная")
        for row in rows.values():
            self.assertIn(row["billing"], ("free", "paid", ""))

    def test_api_serializer_passes_billing(self):
        from ai.admin.model_status import _serialize_model_status_rows_for_api

        payload = _serialize_model_status_rows_for_api([
            {"key": "A", "billing": "paid", "billing_label": "Платная"},
        ])[0]
        self.assertEqual(payload["billing"], "paid")
        self.assertEqual(payload["billing_label"], "Платная")

    def test_billing_does_not_leak_to_user_or_arm_options(self):
        from ai.services.model_health import (
            get_arm_solve_model_options,
            get_available_model_options,
        )

        for option in get_available_model_options():
            self.assertNotIn("billing", option)
            self.assertNotIn("billing_label", option)
        for option in get_arm_solve_model_options():
            self.assertNotIn("billing", option)
            self.assertNotIn("billing_label", option)

    def test_template_js_and_css_render_billing(self):
        from pathlib import Path
        from django.template.loader import get_template

        base = Path(__file__).resolve().parent.parent.parent
        src = get_template("admin/ai/model_status.html").template.source
        self.assertIn("<th>Оплата</th>", src)
        self.assertIn("billing-{{ row.billing }}", src)
        js = (base / "static" / "admin" / "ai" / "model_status" / "index.js").read_text(
            encoding="utf-8")
        self.assertIn("billing-${escapeHtml(row.billing", js)
        css = (base / "static" / "admin" / "ai" / "model_status" / "index.css").read_text(
            encoding="utf-8")
        self.assertIn(".billing-free", css)
        self.assertIn(".billing-paid", css)

class LanguageRequirementsTests(SimpleTestCase):
    """Приписки курса к коду решения (services/language_requirements.py).

    Без них часть решений падает на dl.gsu.by с нераспознаваемой причиной
    («Причина не распознана») или с «Unknown instruction» (#2606916,
    очередь 15231484, DelTA4_NIT1): массивы нужно объявлять на 100 элементов,
    а для i8086 — только инструкции 8086.
    """

    def test_mpa_requirements_by_extension_and_by_name(self):
        from ai.services.language_requirements import language_requirements

        by_ext = language_requirements("", file_extension=".mpc")
        self.assertIn("100", by_ext)
        self.assertIn("С-МПА", by_ext)
        # По названию языка (чат знает только название) — тот же текст.
        self.assertEqual(language_requirements("C-MPA (С-МПА)"), by_ext)
        self.assertEqual(language_requirements("С-МПА"), by_ext)

    def test_asm86_requirements(self):
        from ai.services.language_requirements import language_requirements

        text = language_requirements("", file_extension=".i86")
        self.assertIn("8086", text)
        self.assertIn("100", text)
        # .asm — тот же язык курса (Ассемблер i8086).
        self.assertEqual(language_requirements("", file_extension=".asm"), text)
        self.assertEqual(language_requirements("Ассемблер i8086"), text)

    def test_other_languages_have_no_requirements(self):
        from ai.services.language_requirements import language_requirements

        self.assertEqual(language_requirements("Python"), "")
        self.assertEqual(language_requirements("", file_extension=".py"), "")

    def test_ui_language_suffix(self):
        from ai.services.language_requirements import language_requirements

        en = language_requirements("", file_extension=".mpc", ui_suffix="en")
        self.assertIn("100", en)
        self.assertNotIn("Требования языка", en)
        fr = language_requirements("", file_extension=".i86", ui_suffix="fr")
        self.assertIn("100", fr)
        # Неизвестный суффикс → русский текст, а не пусто.
        self.assertIn("Требования языка", language_requirements("", file_extension=".mpc", ui_suffix="xx"))

    def test_batch_solve_message_contains_requirements(self):
        from ai.runners.arm_runner import _build_solve_message

        mpa = _build_solve_message("Условие", "C-MPA (С-МПА)", "Тема", file_extension=".mpc")
        self.assertIn("100", mpa)
        asm = _build_solve_message("Условие", "Ассемблер i8086", "Тема", file_extension=".i86")
        self.assertIn("8086", asm)
        # Обычный язык — курсовых приписок нет.
        py = _build_solve_message("Условие", "Python", "Тема", file_extension=".py")
        self.assertNotIn("Требования языка", py)

class ModelErrorAutoRetryTests(TransactionTestCase):
    """Автоповтор «Сбой ответа модели» ×5.

    ТЗ пользователя: сбой СНАЧАЛА выводится в журнал прогона, потом запрос
    СРАЗУ пересылается — и так до 5 раз.
    """

    def setUp(self):
        from ai.runners import arm_runner
        self.arm_runner = arm_runner
        self.run_id = "mretry-" + uuid.uuid4().hex[:8]
        now_ts = time.time()
        arm_runner._jobs[self.run_id] = {
            "run_id": self.run_id, "run_type": "batch", "status": "running",
            "error_message": "", "total_models": 1, "total_pairs": 1,
            "completed_pairs": 0, "completed_models": 0,
            "current_model_key": "", "current_model_title": "",
            "current_task_node_id": "", "current_task_name": "",
            "model_progress": [], "results": [], "report": None,
            "log_lines": [],
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }

    def tearDown(self):
        self.arm_runner._jobs.pop(self.run_id, None)

    def _ctx(self):
        return {"run_id": self.run_id, "user_id": 1}

    def _log_lines(self):
        job = self.arm_runner._jobs.get(self.run_id) or {}
        return [str(l.get("text") or "") for l in (job.get("log_lines") or [])]

    def _model(self, handler):
        return {"key": "M1", "title": "Model 1", "handler": handler}

    def test_five_attempts_and_log_lines(self):
        """Всегда сбой → ровно 5 попыток, 4 строки «повтор» + финальная."""
        calls = {"n": 0}

        async def handler(messages, conv_id):
            calls["n"] += 1
            return ("Ошибка 429: превышен лимит запросов", 0, True, False, 0)

        response, _gen = self.arm_runner._call_model_with_retries(
            self._ctx(), self._model(handler), "msg", "cid", "Задача А",
        )
        self.assertEqual(calls["n"], 5)
        self.assertTrue(self.arm_runner._is_model_error(response))
        lines = self._log_lines()
        self.assertEqual(len(lines), 5)
        self.assertIn("повтор 2/5", lines[0])
        self.assertIn("повтор 5/5", lines[3])
        self.assertIn("попыток 5", lines[4])
        self.assertIn("Сбой ответа модели (Model 1)", lines[0])

    def test_failure_logged_before_next_call(self):
        """Сбой печатается ДО следующего вызова модели (порядок ТЗ)."""
        seen = []

        async def handler(messages, conv_id):
            seen.append(list(self._log_lines()))
            return ("Ошибка 500: провайдер упал", 0, True, False, 0)

        self.arm_runner._call_model_with_retries(
            self._ctx(), self._model(handler), "msg", "cid", "Задача Б",
        )
        self.assertEqual(len(seen), 5)
        self.assertEqual(seen[0], [])
        self.assertEqual(len(seen[1]), 1)
        self.assertIn("повтор 2/5", seen[1][0])
        self.assertEqual(len(seen[4]), 4)

    def test_success_after_first_failure(self):
        """Сбой → повтор → успех: 2 вызова, одна строка лога."""
        calls = {"n": 0}

        async def handler(messages, conv_id):
            calls["n"] += 1
            if calls["n"] == 1:
                return ("Ошибка 503", 0, True, False, 0)
            return ("Готово", 5, False, False, 2)

        response, _gen = self.arm_runner._call_model_with_retries(
            self._ctx(), self._model(handler), "msg", "cid", "Задача В",
        )
        self.assertEqual(calls["n"], 2)
        self.assertFalse(self.arm_runner._is_model_error(response))
        lines = self._log_lines()
        self.assertEqual(len(lines), 1)
        self.assertIn("повтор 2/5", lines[0])

    def test_provider_exception_raised_after_attempts(self):
        """Провайдер бросил исключение → тоже повтор, потом исключение наружу."""
        calls = {"n": 0}

        async def handler(messages, conv_id):
            calls["n"] += 1
            raise RuntimeError("провайдер недоступен")

        with self.assertRaises(RuntimeError):
            self.arm_runner._call_model_with_retries(
                self._ctx(), self._model(handler), "msg", "cid", "Задача Г",
            )
        self.assertEqual(calls["n"], 5)
        self.assertEqual(len(self._log_lines()), 5)

    def test_worker_marks_pair_model_error(self):
        """Интеграция: пара с постоянным сбоем модели → вердикт/причина."""
        from ai.models import AIModelTestResult, AIModelTestRun, Task
        calls = {"n": 0}

        async def handler(messages, conv_id):
            calls["n"] += 1
            return ("Ошибка 429: превышен лимит запросов", 0, True, False, 0)

        user = get_user_model().objects.create_user(
            username="mretry-user", password="x",
        )
        lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        topic = Topic.objects.create(
            topic_name_ru="Автоповтор", programming_language=lang,
        )
        task = Task.objects.create(
            node_id=9311, task_id=9411, name="A", statement="Сложите a и b",
            topic=topic, programming_language=lang, file_extension=".pas",
        )
        run_id = "mretry-run-" + uuid.uuid4().hex[:8]
        self.arm_runner._jobs[run_id] = dict(
            self.arm_runner._jobs[self.run_id], run_id=run_id, log_lines=[],
        )
        try:
            self.arm_runner._run_batch_job_worker(
                run_id, [task.node_id], [self._model(handler)], user.id, "DLSID-1",
                ui_language="Русский", dl_test=True,
            )
        finally:
            self.arm_runner._jobs.pop(run_id, None)
        run = AIModelTestRun.objects.get(run_id=run_id)
        row = AIModelTestResult.objects.get(run=run, model_key="M1")
        self.assertEqual(row.failure_reason, "model_error")
        self.assertEqual(row.verdict, "failed")
        self.assertEqual(calls["n"], 5)
        report = run.report or {}
        self.assertTrue((report.get("log_lines") or []))
        self.assertIn("Сбой ответа модели", report["log_lines"][0]["text"])


class UserModelHealthTests(TestCase):
    """Личные модели пользователей (AIUserModel) попадают в «Состояние
    моделей» и health-check наравне со статичными моделями каталога."""

    def setUp(self):
        from ai.models import AIUserModel
        from ai.services import model_health

        model_health._refresh_progress.clear()
        self.owner = get_user_model().objects.create_user(
            username="hm-owner", password="x",
        )
        self.model = AIUserModel.objects.create(
            user=self.owner,
            title="Личная модель",
            provider=AIUserModel.PROVIDER_OPENAI,
            model_id="gpt-4o-mini",
            supports_vision=True,
            supports_think=True,
        )
        self.key = f"User_{self.model.pk}"

    def tearDown(self):
        from ai.services import model_health
        model_health._refresh_progress.clear()

    def _sweep(self, fake_call):
        """Sweep с пустым каталогом статичных обработчиков и подменённым вызовом
        личной модели (без сетевых запросов)."""
        from ai.services.model_health import run_model_health_check

        with patch("ai.services.model_health.get_runtime_model_handlers", return_value={}), \
                patch("ai.services.user_models.call_user_model", side_effect=fake_call), \
                patch("ai.services.model_health._maybe_autorecover_web_deepseek"), \
                patch("ai.services.model_health._maybe_autorecover_kimi"), \
                patch("ai.services.model_health.time.sleep"):
            return run_model_health_check(force=False)

    def test_status_rows_include_active_user_model(self):
        from ai.services.model_health import get_model_status_rows

        rows = {row["key"]: row for row in get_model_status_rows()}
        self.assertIn(self.key, rows)
        row = rows[self.key]
        # Название с владельцем — чтобы админ отличал личные модели.
        self.assertEqual(row["title"], "Личная модель — hm-owner")
        self.assertEqual(
            row["capabilities"],
            {"text": True, "vision": True, "reasoning": True},
        )
        self.assertEqual(row["implemented"], row["capabilities"])
        self.assertEqual(row["billing"], "")
        self.assertEqual(row["billing_label"], "")
        self.assertFalse(row["is_active"])
        self.assertIsNone(row["window_date"])

    def test_status_row_reflects_user_model_capabilities(self):
        from ai.models import AIUserModel
        from ai.services.model_health import get_model_status_rows

        plain = AIUserModel.objects.create(
            user=self.owner,
            title="Текстовая",
            provider=AIUserModel.PROVIDER_OPENAI,
            model_id="gpt-4o",
            supports_vision=False,
            supports_think=False,
        )
        rows = {row["key"]: row for row in get_model_status_rows()}
        self.assertEqual(
            rows[f"User_{plain.pk}"]["capabilities"],
            {"text": True, "vision": False, "reasoning": False},
        )

    def test_status_row_uses_current_window_availability(self):
        from ai.models import AIModelAvailability
        from ai.services.model_health import (
            get_health_window_date,
            get_model_status_rows,
        )

        window_date = get_health_window_date()
        AIModelAvailability.objects.create(
            model_key=self.key,
            model_title="Личная модель — hm-owner",
            is_available=True,
            window_date=window_date,
            last_http_code=200,
            last_message="2",
        )
        row = {r["key"]: r for r in get_model_status_rows()}[self.key]
        self.assertTrue(row["is_active"])
        self.assertEqual(row["status_label"], "Активна")
        self.assertEqual(row["window_date"], window_date)
        self.assertTrue(row["is_current_window"])
        self.assertEqual(row["last_http_code"], 200)
        self.assertEqual(row["last_http_code_label"], "OK")

    def test_inactive_user_model_excluded_from_status_and_sweep(self):
        from ai.services.model_health import (
            _health_check_targets,
            get_model_status_rows,
        )

        self.model.is_active = False
        self.model.save(update_fields=["is_active"])
        keys = {row["key"] for row in get_model_status_rows()}
        self.assertNotIn(self.key, keys)
        self.assertNotIn(self.key, [t["key"] for t in _health_check_targets({})])

    def test_deleted_user_model_excluded_from_status_even_with_stale_availability(self):
        from ai.models import AIModelAvailability
        from ai.services.model_health import (
            get_health_window_date,
            get_model_status_rows,
        )

        AIModelAvailability.objects.create(
            model_key=self.key,
            model_title="Личная модель — hm-owner",
            is_available=True,
            window_date=get_health_window_date(),
        )
        self.model.delete()
        keys = {row["key"] for row in get_model_status_rows()}
        self.assertNotIn(self.key, keys)

    def test_user_model_key_matches_selector_and_lookup(self):
        from ai.services.user_models import (
            find_user_model,
            user_model_key,
            user_model_options,
        )

        self.assertEqual(user_model_key(self.model), self.key)
        self.assertEqual(user_model_options(self.owner)[0]["key"], self.key)
        self.assertEqual(find_user_model(self.owner, self.key), self.model)
        # Чужой пользователь по этому же ключу модель не получает.
        other = get_user_model().objects.create_user(username="hm-other", password="x")
        self.assertIsNone(find_user_model(other, self.key))

    def test_arm_and_global_selector_do_not_include_user_models(self):
        from django.core.cache import cache
        from ai.models import AIModelAvailability
        from ai.services.model_health import (
            get_arm_solve_model_options,
            get_available_model_options,
            get_health_window_date,
        )

        # Даже доступная личная модель не утекает в ARM и глобальный селектор:
        # там только статичный каталог (личные модели добавляются отдельным
        # optgroup на клиентских страницах).
        AIModelAvailability.objects.create(
            model_key=self.key,
            model_title="Личная модель — hm-owner",
            is_available=True,
            window_date=get_health_window_date(),
            last_http_code=200,
        )
        cache.clear()
        arm_keys = {opt["key"] for opt in get_arm_solve_model_options()}
        self.assertNotIn(self.key, arm_keys)
        selector_keys = {opt["key"] for opt in get_available_model_options()}
        self.assertNotIn(self.key, selector_keys)

    def test_sweep_checks_user_model_and_persists_availability(self):
        from ai.models import AIModelAvailability
        from ai.services.model_health import (
            MODEL_CATALOG_KEYS,
            get_health_window_date,
            get_refresh_progress,
        )

        calls = []

        async def fake_call(model, message, client_id="", images=None):
            calls.append((model.pk, message, client_id))
            return ("2", 5, False, False, 7)

        self.assertTrue(self._sweep(fake_call))

        self.assertEqual(len(calls), 1)
        model_pk, message, client_id = calls[0]
        self.assertEqual(model_pk, self.model.pk)
        self.assertEqual(message, "Ответь только одной цифрой без пояснений: 1+1=?")
        self.assertTrue(client_id.startswith("health-"))
        self.assertIn(self.key, client_id)

        row = AIModelAvailability.objects.get(
            model_key=self.key, window_date=get_health_window_date(),
        )
        self.assertTrue(row.is_available)
        self.assertEqual(row.last_http_code, 200)
        self.assertEqual(row.last_message, "2")
        self.assertIn("Личная модель", row.model_title)

        progress = get_refresh_progress()
        self.assertEqual(progress["total"], len(MODEL_CATALOG_KEYS) + 1)
        self.assertEqual(progress["completed"], progress["total"])
        self.assertEqual(progress["status"], "completed")

    def test_sweep_marks_user_model_unavailable_on_api_error(self):
        from ai.models import AIModelAvailability
        from ai.services.model_health import get_health_window_date

        calls = []

        async def fake_call(model, message, client_id="", images=None):
            calls.append(1)
            # Ошибка содержит цифру «2» — классификатор не должен принять её
            # за правильный ответ healthcheck-промпта.
            return ("Модель вернула ошибку 429, подождите 2 минуты", 0, True, False, 0)

        self.assertTrue(self._sweep(fake_call))
        self.assertEqual(len(calls), 1)
        row = AIModelAvailability.objects.get(
            model_key=self.key, window_date=get_health_window_date(),
        )
        self.assertFalse(row.is_available)
        self.assertEqual(row.last_http_code, 429)
        self.assertTrue(row.last_message.startswith("Ошибка API:"))
        self.assertIn("2 минуты", row.last_message)

    def test_sweep_retries_transient_user_model_failure_once(self):
        from ai.models import AIModelAvailability
        from ai.services.model_health import get_health_window_date

        calls = []

        async def fake_call(model, message, client_id="", images=None):
            calls.append(1)
            if len(calls) == 1:
                return ("Таймаут при подключении к модели. Попробуйте позже.", 0, True, False, 0)
            return ("2", 5, False, False, 7)

        self.assertTrue(self._sweep(fake_call))
        self.assertEqual(len(calls), 2)
        row = AIModelAvailability.objects.get(
            model_key=self.key, window_date=get_health_window_date(),
        )
        self.assertTrue(row.is_available)
        self.assertEqual(row.last_http_code, 200)

    def test_sweep_handles_user_model_exception(self):
        from ai.models import AIModelAvailability
        from ai.services.model_health import get_health_window_date

        calls = []

        async def fake_call(model, message, client_id="", images=None):
            calls.append(1)
            raise RuntimeError("network down")

        self.assertTrue(self._sweep(fake_call))
        # Исключение считается transient → один повтор, затем честный FAIL.
        self.assertEqual(len(calls), 2)
        row = AIModelAvailability.objects.get(
            model_key=self.key, window_date=get_health_window_date(),
        )
        self.assertFalse(row.is_available)
        self.assertIsNone(row.last_http_code)
        self.assertIn("Health check exception", row.last_message)

    def test_admin_badges_and_api_serialization_for_user_model(self):
        from ai.admin.model_status import (
            _serialize_model_status_rows_for_api,
            _with_capability_badges,
        )
        from ai.services.model_health import get_model_status_rows

        rows = _with_capability_badges(get_model_status_rows())
        user_row = next(row for row in rows if row["key"] == self.key)
        # supports_vision/supports_think=True и обе возможности реализованы.
        for cap in ("text", "vision", "reasoning"):
            self.assertIn("cap-on", user_row["cap_classes"][cap]["class"])
        payload = _serialize_model_status_rows_for_api([user_row])[0]
        self.assertEqual(payload["key"], self.key)
        self.assertEqual(payload["title"], "Личная модель — hm-owner")
        self.assertEqual(payload["billing"], "")
        self.assertEqual(payload["billing_label"], "")
