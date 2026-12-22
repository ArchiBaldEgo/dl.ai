# Дополнительные тесты непокрытых ветвей ai/services/model_health.py.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

import asyncio
from datetime import datetime, date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from ai.core.constants import MOSCOW_TZ
from ai.models import AIUserModel, AIModelAvailability, AIModelHealthRun


class HealthWindowAndParsingExtraTests(SimpleTestCase):
    def test_health_window_date_explicit_now_before_and_after_4am(self):
        from ai.services.model_health import get_health_window_date

        before = datetime(2026, 1, 10, 3, 59, 59, tzinfo=MOSCOW_TZ)
        exactly = datetime(2026, 1, 10, 4, 0, 0, tzinfo=MOSCOW_TZ)
        after = datetime(2026, 1, 10, 12, 0, 0, tzinfo=MOSCOW_TZ)
        self.assertEqual(get_health_window_date(before), date(2026, 1, 9))
        self.assertEqual(get_health_window_date(exactly), date(2026, 1, 10))
        self.assertEqual(get_health_window_date(after), date(2026, 1, 10))

    def test_extract_response_text_variants(self):
        from ai.services.model_health import _extract_response_text

        self.assertEqual(_extract_response_text(()), "")
        self.assertEqual(_extract_response_text((None, 1)), "")
        self.assertEqual(_extract_response_text(("  2  ", 1)), "2")
        self.assertEqual(_extract_response_text(None), "")
        self.assertEqual(_extract_response_text(" 3 "), "3")
        self.assertEqual(_extract_response_text(2), "2")

    def test_healthy_response_word_and_error_markers(self):
        from ai.services.model_health import _is_healthy_response

        self.assertTrue(_is_healthy_response("two"))
        self.assertTrue(_is_healthy_response("Two answer"))
        self.assertTrue(_is_healthy_response("ответ 2."))
        self.assertTrue(_is_healthy_response("два"))
        self.assertFalse(_is_healthy_response("2 минуты rate limit"))
        self.assertFalse(_is_healthy_response(""))

    def test_extract_http_code_from_message_variants(self):
        from ai.services.model_health import _extract_http_code_from_message

        self.assertIsNone(_extract_http_code_from_message(""))
        self.assertIsNone(_extract_http_code_from_message(None))
        self.assertEqual(_extract_http_code_from_message("код 404 страница"), 404)
        self.assertIsNone(_extract_http_code_from_message("код 999"))
        self.assertIsNone(_extract_http_code_from_message("no digits here"))

    def test_http_code_labels_and_unknown_ranges(self):
        from ai.services.model_health import get_http_code_label

        self.assertEqual(get_http_code_label(None), "Нет ответа / сетевая ошибка")
        self.assertEqual(get_http_code_label(402), "Требуется оплата (закончились кредиты)")
        self.assertEqual(get_http_code_label(201), "Успешный ответ")
        self.assertEqual(get_http_code_label(301), "Перенаправление")
        self.assertEqual(get_http_code_label(418), "Ошибка в запросе")
        self.assertEqual(get_http_code_label(599), "Ошибка сервера")
        self.assertEqual(get_http_code_label(99), "Неизвестный код (99)")
        self.assertEqual(get_http_code_label(600), "Неизвестный код (600)")

    def test_runtime_model_handlers_skips_missing_handlers(self):
        from ai.services import model_health

        async def handler(message, client_id):
            return ("2", 0, False, False, 0)

        with patch.object(model_health, "MODEL_CATALOG_KEYS", ["A", "B"]), \
                patch.object(model_health.registry, "handler",
                             side_effect=lambda key: None if key == "A" else handler), \
                patch.object(model_health.registry, "title", side_effect=lambda key: f"T:{key}"):
            handlers = model_health.get_runtime_model_handlers()
        self.assertEqual(list(handlers), ["B"])
        self.assertEqual(handlers["B"]["title"], "T:B")
        self.assertIs(handlers["B"]["handler"], handler)

    def test_health_check_targets_combines_catalog_and_user_models(self):
        from ai.services import model_health

        user_target = {
            "key": "User_1",
            "title": "Личная",
            "handler_info": {"title": "Личная", "handler": lambda: None},
        }
        static_handler = {"title": "A", "handler": lambda: None}
        with patch.object(model_health, "MODEL_CATALOG_KEYS", ["A"]), \
                patch.object(model_health.registry, "title", return_value="T:A"), \
                patch.object(model_health, "_user_model_health_targets",
                             return_value=[user_target]):
            targets = model_health._health_check_targets({"A": static_handler})
        self.assertEqual([t["key"] for t in targets], ["A", "User_1"])
        self.assertEqual(targets[0]["handler_info"], static_handler)
        self.assertEqual(targets[1]["handler_info"], user_target["handler_info"])

    def test_make_user_model_health_handler_error_and_short_results(self):
        from ai.services.model_health import _make_user_model_health_handler

        model = object()

        async def _run(result):
            with patch("ai.services.user_models.call_user_model",
                       new=AsyncMock(return_value=result)):
                return await _make_user_model_health_handler(model)("hi", "cid")

        self.assertEqual(
            asyncio.run(_run(("bad 2", 0, True, False, 0))),
            ("Ошибка API: bad 2", 0, True, False, 0),
        )
        success = ("2", 5, False, False, 7)
        self.assertEqual(asyncio.run(_run(success)), success)
        self.assertEqual(asyncio.run(_run(())), ())
        self.assertEqual(asyncio.run(_run(("only",))), ("only",))


class ModelHealthStorageAndAutorecoveryExtraTests(TestCase):
    def test_save_availability_truncates_message_and_updates_existing(self):
        from ai.services.model_health import _save_availability

        window = date(2026, 1, 1)
        _save_availability(window, "K", "T", False, 10, "x" * 2500, 500)
        row = AIModelAvailability.objects.get(model_key="K", window_date=window)
        self.assertEqual(len(row.last_message), 2000)
        self.assertEqual(row.last_http_code, 500)

        _save_availability(window, "K", "T2", True, 5, None, 200)
        row.refresh_from_db()
        self.assertEqual(AIModelAvailability.objects.filter(model_key="K").count(), 1)
        self.assertEqual(row.model_title, "T2")
        self.assertTrue(row.is_available)
        self.assertEqual(row.last_message, "")
        self.assertEqual(row.last_http_code, 200)

    def test_maybe_autorecover_web_deepseek_restarted_still_down_suffix(self):
        from ai.services.model_health import _maybe_autorecover_web_deepseek

        window = date(2026, 1, 1)
        row = AIModelAvailability.objects.create(
            window_date=window, model_key="Web_DeepSeek", model_title="t",
            is_available=False, last_message="down",
        )
        with patch("ai.services.model_health.restart_bot_pool", return_value=True), \
                patch("ai.services.model_health._check_one_model",
                      return_value={"is_available": False, "last_message": "err",
                                    "last_http_code": None, "response_time_ms": 1}), \
                patch("ai.services.model_health.time.sleep"):
            _maybe_autorecover_web_deepseek({}, window)
        row.refresh_from_db()
        self.assertIn("[автоподъём: модель всё ещё недоступна]", row.last_message)

    def test_maybe_autorecover_kimi_disabled_and_no_down(self):
        from ai.services.model_health import _maybe_autorecover_kimi

        window = date(2026, 1, 1)
        with override_settings(AI_WEB_KIMI_AUTORECOVERY=False), \
                patch("ai.services.model_health.restart_kimi_bot_pool") as restart:
            _maybe_autorecover_kimi({}, window)
            restart.assert_not_called()

        AIModelAvailability.objects.create(
            window_date=window, model_key="Web_Kimi", model_title="t",
            is_available=True,
        )
        with patch("ai.services.model_health.restart_kimi_bot_pool") as restart:
            _maybe_autorecover_kimi({}, window)
            restart.assert_not_called()

    def test_maybe_autorecover_kimi_restart_failure_annotates(self):
        from ai.services.model_health import _maybe_autorecover_kimi

        window = date(2026, 1, 1)
        row = AIModelAvailability.objects.create(
            window_date=window, model_key="Web_Kimi", model_title="t",
            is_available=False, last_message="down",
        )
        with patch("ai.services.model_health.restart_kimi_bot_pool", return_value=False):
            _maybe_autorecover_kimi({}, window)
        row.refresh_from_db()
        self.assertEqual(row.last_message, "Автоподъём не удался: бот-пул Kimi недоступен")

    def test_maybe_autorecover_kimi_restart_success_ok_and_db_errors_swallowed(self):
        from ai.services.model_health import _maybe_autorecover_kimi

        window = date(2026, 1, 1)
        row = AIModelAvailability.objects.create(
            window_date=window, model_key="Web_Kimi", model_title="t",
            is_available=False, last_message="down",
        )
        with patch("ai.services.model_health.restart_kimi_bot_pool", return_value=True), \
                patch("ai.services.model_health._check_one_model",
                      return_value={"is_available": True, "last_message": "2",
                                    "last_http_code": 200, "response_time_ms": 1}), \
                patch("ai.services.model_health.time.sleep"):
            _maybe_autorecover_kimi({}, window)
        row.refresh_from_db()
        self.assertTrue(row.last_message.endswith("[автоподъём: ок]"))

        # Ошибка БД при косметической аннотации не должна всплывать наружу.
        AIModelAvailability.objects.filter(pk=row.pk).update(
            is_available=False, last_message="down2",
        )
        with patch("ai.services.model_health.restart_kimi_bot_pool", return_value=False), \
                patch("ai.services.model_health._save_availability",
                      side_effect=Exception("DB down")):
            _maybe_autorecover_kimi({}, window)

        # Строка исчезла после перепроверки — аннотировать нечего.
        with patch("ai.services.model_health.restart_kimi_bot_pool", return_value=True), \
                patch("ai.services.model_health._check_one_model",
                      side_effect=lambda *a, **kw: (
                          AIModelAvailability.objects.filter(pk=row.pk).delete(),
                          {"is_available": True, "last_message": "2",
                           "last_http_code": 200, "response_time_ms": 1},
                      )[1]), \
                patch("ai.services.model_health.time.sleep"):
            _maybe_autorecover_kimi({}, window)

    def test_autorecover_annotation_exception_is_swallowed(self):
        from ai.services.model_health import _maybe_autorecover_web_deepseek

        window = date(2026, 1, 1)
        AIModelAvailability.objects.create(
            window_date=window, model_key="Web_DeepSeek", model_title="t",
            is_available=False, last_message="down",
        )
        with patch("ai.services.model_health.restart_bot_pool", return_value=True), \
                patch("ai.services.model_health._check_one_model",
                      return_value={"is_available": True, "last_message": "2",
                                    "last_http_code": 200, "response_time_ms": 1}), \
                patch("ai.services.model_health.time.sleep"), \
                patch.object(AIModelAvailability, "save", side_effect=Exception("DB down")):
            _maybe_autorecover_web_deepseek({}, window)


class ModelHealthSchedulerProgressExtraTests(TestCase):
    def setUp(self):
        from ai.services import model_health
        model_health._refresh_progress.clear()

    def tearDown(self):
        from ai.services import model_health
        model_health._refresh_progress.clear()
        model_health._scheduler_started = False
        model_health._manual_refresh_started = False

    def test_seconds_until_next_4am(self):
        from ai.services.model_health import _seconds_until_next_4am_moscow

        before = datetime(2026, 1, 10, 3, 0, 0, tzinfo=MOSCOW_TZ)
        self.assertEqual(_seconds_until_next_4am_moscow(before), 3600)
        at = datetime(2026, 1, 10, 4, 0, 0, tzinfo=MOSCOW_TZ)
        self.assertEqual(_seconds_until_next_4am_moscow(at), 86400)
        almost = datetime(2026, 1, 10, 3, 59, 59, 900000, tzinfo=MOSCOW_TZ)
        self.assertEqual(_seconds_until_next_4am_moscow(almost), 1)

    def test_is_model_health_refresh_running_branches(self):
        from ai.services import model_health

        with patch.object(model_health, "_manual_refresh_started", True):
            self.assertTrue(model_health.is_model_health_refresh_running())
        with patch.object(model_health, "_manual_refresh_started", False):
            self.assertFalse(model_health.is_model_health_refresh_running())
            AIModelHealthRun.objects.create(
                window_date=model_health.get_health_window_date(),
                status=AIModelHealthRun.STATUS_RUNNING,
                started_at=timezone.now(),
                finished_at=None,
                error_message="",
            )
            self.assertTrue(model_health.is_model_health_refresh_running())

    def test_recover_stale_runs_marks_old_running_only(self):
        from ai.services.model_health import _recover_stale_runs

        stale = AIModelHealthRun.objects.create(
            window_date=date(2025, 12, 30),
            status=AIModelHealthRun.STATUS_RUNNING,
            started_at=timezone.now() - timedelta(minutes=5),
            finished_at=None,
            error_message="",
        )
        fresh = AIModelHealthRun.objects.create(
            window_date=date(2025, 12, 31),
            status=AIModelHealthRun.STATUS_RUNNING,
            started_at=timezone.now(),
            finished_at=None,
            error_message="",
        )
        with self.assertLogs("ai.services.model_health", level="WARNING") as logs:
            _recover_stale_runs()
        stale.refresh_from_db()
        fresh.refresh_from_db()
        self.assertEqual(stale.status, AIModelHealthRun.STATUS_FAILED)
        self.assertIn("Recovered:", stale.error_message)
        self.assertIsNotNone(stale.finished_at)
        self.assertEqual(fresh.status, AIModelHealthRun.STATUS_RUNNING)
        self.assertTrue(any("Recovered 1 stale" in line for line in logs.output))

        # Повторный вызов без зависших записей ничего не логирует.
        _recover_stale_runs()

    def test_manual_refresh_worker_success_and_failure(self):
        from ai.services import model_health

        model_health._manual_refresh_started = True
        with patch("ai.services.model_health.close_old_connections") as close, \
                patch("ai.services.model_health.run_model_health_check") as run:
            model_health._manual_refresh_worker()
        run.assert_called_once_with(force=True)
        self.assertEqual(close.call_count, 2)
        self.assertFalse(model_health._manual_refresh_started)

        model_health._manual_refresh_started = True
        with patch("ai.services.model_health.close_old_connections"), \
                patch("ai.services.model_health.run_model_health_check",
                      side_effect=RuntimeError("boom")):
            with self.assertLogs("ai.services.model_health", level="ERROR"):
                model_health._manual_refresh_worker()
        self.assertFalse(model_health._manual_refresh_started)

    def test_trigger_model_health_refresh_async_starts_thread_once(self):
        from ai.services import model_health

        started_threads = []

        class FakeThread:
            def __init__(self, target=None, name=None, daemon=None):
                self.target = target
                self.name = name
                self.daemon = daemon
                started_threads.append(self)

            def start(self):
                self.started = True

        with patch.dict("os.environ", {"AI_DISABLE_HEALTH_SCHEDULER": "0"}), \
                patch.object(model_health, "_manual_refresh_started", False), \
                patch.object(model_health, "_has_recent_running_run", return_value=False), \
                patch.object(model_health.threading, "Thread", FakeThread):
            self.assertTrue(model_health.trigger_model_health_refresh_async())
            self.assertEqual(len(started_threads), 1)
            self.assertTrue(started_threads[0].started)
            self.assertTrue(started_threads[0].daemon)
            self.assertFalse(model_health.trigger_model_health_refresh_async())

        started_threads.clear()
        with patch.dict("os.environ", {"AI_DISABLE_HEALTH_SCHEDULER": "0"}), \
                patch.object(model_health, "_manual_refresh_started", False), \
                patch.object(model_health, "_has_recent_running_run", return_value=True), \
                patch.object(model_health.threading, "Thread", FakeThread):
            self.assertFalse(model_health.trigger_model_health_refresh_async())
        self.assertEqual(started_threads, [])

    def test_start_model_health_scheduler_idempotent_and_recovers(self):
        from ai.services import model_health

        started_threads = []

        class FakeThread:
            def __init__(self, target=None, name=None, daemon=None):
                self.target = target
                self.name = name
                self.daemon = daemon
                started_threads.append(self)

            def start(self):
                self.started = True

        model_health._scheduler_started = False
        with patch.object(model_health, "_recover_stale_runs") as recover, \
                patch.object(model_health.threading, "Thread", FakeThread):
            model_health.start_model_health_scheduler()
            model_health.start_model_health_scheduler()
        recover.assert_called_once()
        self.assertEqual(len(started_threads), 1)
        self.assertTrue(started_threads[0].started)
        self.assertTrue(model_health._scheduler_started)

        # Ошибка recovery не мешает запуску потока.
        model_health._scheduler_started = False
        started_threads.clear()
        with patch.object(model_health, "_recover_stale_runs",
                          side_effect=RuntimeError("DB down")), \
                patch.object(model_health.threading, "Thread", FakeThread):
            with self.assertLogs("ai.services.model_health", level="WARNING"):
                model_health.start_model_health_scheduler()
        self.assertEqual(len(started_threads), 1)

    def test_scheduler_loop_normal_and_error_wait(self):
        from ai.services import model_health

        with patch.object(model_health, "close_old_connections") as close, \
                patch.object(model_health, "run_model_health_check", return_value=None), \
                patch.object(model_health, "_seconds_until_next_4am_moscow",
                             return_value=123) as seconds, \
                patch.object(model_health.time, "sleep",
                             side_effect=StopIteration("stop")) as sleep:
            with self.assertRaises(StopIteration):
                model_health._scheduler_loop()
        seconds.assert_called_once()
        sleep.assert_called_once_with(123)
        self.assertEqual(close.call_count, 2)

        with patch.object(model_health, "close_old_connections"), \
                patch.object(model_health, "run_model_health_check",
                             side_effect=RuntimeError("DB down")), \
                patch.object(model_health.time, "sleep",
                             side_effect=StopIteration("stop")) as sleep:
            with self.assertLogs("ai.services.model_health", level="ERROR"):
                with self.assertRaises(StopIteration):
                    model_health._scheduler_loop()
        sleep.assert_called_once_with(300)

    def test_run_sweep_callback_error_swallowed_and_failure_row_updated(self):
        from ai.services import model_health

        detail = {"key": "K", "title": "T", "is_available": False,
                  "last_http_code": None, "last_message": "x",
                  "response_time_ms": 1}
        seen = []

        def callback(item):
            seen.append(item)
            raise RuntimeError("callback boom")

        with patch.object(model_health, "get_runtime_model_handlers", return_value={}), \
                patch.object(model_health, "_health_check_targets",
                             return_value=[{"key": "K", "title": "T", "handler_info": None}]), \
                patch.object(model_health, "_check_one_model", return_value=detail), \
                patch.object(model_health, "_maybe_autorecover_web_deepseek"), \
                patch.object(model_health, "_maybe_autorecover_kimi"):
            with self.assertLogs("ai.services.model_health", level="WARNING"):
                self.assertTrue(model_health.run_model_health_check(
                    force=True, on_model_checked=callback,
                ))
        self.assertEqual(seen, [detail])
        run = AIModelHealthRun.objects.get(window_date=model_health.get_health_window_date())
        self.assertEqual(run.status, AIModelHealthRun.STATUS_COMPLETED)

        with patch.object(model_health, "get_runtime_model_handlers",
                          side_effect=RuntimeError("sweep boom")):
            self.assertFalse(model_health.run_model_health_check(force=True))
        run.refresh_from_db()
        self.assertEqual(run.status, AIModelHealthRun.STATUS_FAILED)
        self.assertEqual(run.error_message, "sweep boom")

    def test_refresh_progress_copy_and_running_runs_filter(self):
        from ai.services import model_health

        with patch.dict(model_health._refresh_progress, {}, clear=True):
            self.assertEqual(model_health.list_model_refresh_runs(), [])
            self.assertEqual(model_health.get_refresh_progress(), {})

        running = {
            "run_id": "r", "status": "running", "total": 3, "completed": 1,
            "current": "T", "created_at_ts": 1.0, "updated_at_ts": 1.0,
        }
        with patch.dict(model_health._refresh_progress, running, clear=True):
            # running виден всегда, даже если updated_at старше cutoff.
            self.assertEqual(len(model_health.list_model_refresh_runs(since_ts=999)), 1)
            copy = model_health.get_refresh_progress()
            copy["status"] = "changed"
            self.assertEqual(model_health.get_refresh_progress()["status"], "running")


class ModelHealthOptionsExtraTests(TestCase):
    def test_all_model_options_use_registry(self):
        from ai.services import model_health

        options = model_health.get_all_model_options()
        self.assertEqual([o["key"] for o in options], model_health.MODEL_CATALOG_KEYS)
        for option in options:
            self.assertEqual(option["title"], model_health.registry.title(option["key"]))
            self.assertEqual(option["capabilities"],
                             model_health.registry.capabilities(option["key"]))

    def test_hidden_and_arm_solve_keys_predicates(self):
        from ai.services import model_health

        self.assertFalse(model_health.is_hidden_from_selectors(""))
        self.assertFalse(model_health.is_hidden_from_selectors(None))
        with patch.object(model_health, "HIDDEN_FROM_SELECTORS_PREFIXES", ("Hidden_",)):
            self.assertTrue(model_health.is_hidden_from_selectors("Hidden_X"))
            self.assertFalse(model_health.is_hidden_from_selectors("Web_X"))

        self.assertFalse(model_health.is_arm_solve_model(""))
        self.assertFalse(model_health.is_arm_solve_model(None))
        self.assertTrue(model_health.is_arm_solve_model("Web_DeepSeek"))
        self.assertTrue(model_health.is_arm_solve_model("Ollama_X"))
        self.assertTrue(model_health.is_arm_solve_model("OR_X"))
        self.assertFalse(model_health.is_arm_solve_model("Groq_X"))

    def test_arm_solve_model_options_notes_and_order(self):
        from ai.services import model_health

        window = model_health.get_health_window_date()
        AIModelAvailability.objects.create(
            window_date=window, model_key="Web_B", model_title="Web B",
            is_available=True,
        )
        AIModelAvailability.objects.create(
            window_date=window, model_key="OR_A", model_title="OR A",
            is_available=False,
        )
        with patch.object(model_health, "MODEL_CATALOG_KEYS",
                          ["Groq_X", "Web_B", "OR_A", "Ollama_C"]), \
                patch.object(model_health, "HIDDEN_FROM_SELECTORS_PREFIXES", ()), \
                patch.object(model_health.registry, "title",
                             side_effect=lambda key: f"Title {key}"), \
                patch.object(model_health.registry, "capabilities",
                             return_value={"text": True, "vision": False, "reasoning": False}):
            options = model_health.get_arm_solve_model_options()
        self.assertEqual([o["key"] for o in options], ["Web_B", "Ollama_C", "OR_A"])
        notes = {o["key"]: o["availability_note"] for o in options}
        self.assertEqual(notes["Web_B"], "")
        self.assertEqual(notes["Ollama_C"], "не проверена")
        self.assertEqual(notes["OR_A"], "неактивна")
        self.assertNotIn("Groq_X", notes)

    def test_available_model_options_fallback_to_latest_window(self):
        from django.core.cache import cache
        from ai.services import model_health

        key = model_health.MODEL_CATALOG_KEYS[0]
        current = model_health.get_health_window_date()
        older = current - timedelta(days=1)
        AIModelAvailability.objects.create(
            window_date=older, model_key=key, model_title="T",
            is_available=True,
        )
        cache.clear()
        options = model_health.get_available_model_options()
        self.assertIn(key, [o["key"] for o in options])

    def test_available_model_options_excludes_hidden_prefixes(self):
        from django.core.cache import cache
        from ai.services import model_health

        key = model_health.MODEL_CATALOG_KEYS[0]
        AIModelAvailability.objects.create(
            window_date=model_health.get_health_window_date(),
            model_key=key, model_title="T", is_available=True,
        )
        cache.clear()
        with patch.object(model_health, "HIDDEN_FROM_SELECTORS_PREFIXES", (key[:4],)):
            self.assertNotIn(key, [o["key"] for o in model_health.get_available_model_options()])

    def test_model_status_rows_latest_fallback_and_billing(self):
        from ai.services import model_health

        current = model_health.get_health_window_date()
        older = current - timedelta(days=1)
        AIModelAvailability.objects.create(
            window_date=current, model_key="A", model_title="A",
            is_available=True, last_http_code=200,
        )
        AIModelAvailability.objects.create(
            window_date=older, model_key="B", model_title="B",
            is_available=False, last_http_code=500,
        )
        AIModelAvailability.objects.create(
            window_date=current - timedelta(days=2), model_key="B", model_title="B",
            is_available=True, last_http_code=200,
        )
        with patch.object(model_health, "MODEL_CATALOG_KEYS", ["A", "B"]), \
                patch.object(model_health, "_user_model_options_for_status", return_value=[]), \
                patch.object(model_health.registry, "title", side_effect=lambda k: f"Title {k}"), \
                patch.object(model_health.registry, "capabilities",
                             return_value={"text": True, "vision": False, "reasoning": False}), \
                patch.object(model_health.registry, "implemented",
                             return_value={"text": True, "vision": False, "reasoning": False}), \
                patch.object(model_health.registry, "billing",
                             side_effect=lambda k: "paid" if k == "B" else ""):
            rows = {r["key"]: r for r in model_health.get_model_status_rows()}
        self.assertTrue(rows["A"]["is_current_window"])
        self.assertEqual(rows["A"]["status_label"], "Активна")
        self.assertEqual(rows["A"]["last_http_code_label"], "OK")
        self.assertEqual(rows["A"]["billing_label"], "")
        self.assertFalse(rows["B"]["is_current_window"])
        self.assertFalse(rows["B"]["is_active"])
        self.assertEqual(rows["B"]["window_date"], older)
        self.assertEqual(rows["B"]["last_http_code_label"], "Внутренняя ошибка сервера")
        self.assertEqual(rows["B"]["billing"], "paid")
        self.assertEqual(rows["B"]["billing_label"], "Платная")

    def test_model_status_rows_no_history(self):
        from ai.services import model_health

        with patch.object(model_health, "MODEL_CATALOG_KEYS", ["A"]), \
                patch.object(model_health, "_user_model_options_for_status", return_value=[]), \
                patch.object(model_health.registry, "title", return_value="Title A"), \
                patch.object(model_health.registry, "capabilities",
                             return_value={"text": True, "vision": False, "reasoning": False}), \
                patch.object(model_health.registry, "implemented",
                             return_value={"text": True, "vision": False, "reasoning": False}), \
                patch.object(model_health.registry, "billing", return_value=""):
            rows = model_health.get_model_status_rows()
        row = rows[0]
        self.assertFalse(row["is_active"])
        self.assertEqual(row["status_label"], "Неактивна")
        self.assertIsNone(row["window_date"])
        self.assertFalse(row["is_current_window"])
        self.assertEqual(row["last_http_code_label"], "Нет ответа / сетевая ошибка")

    def test_health_check_targets_for_active_user_model(self):
        from ai.services.model_health import _user_model_health_targets

        owner = get_user_model().objects.create_user(username="um-target", password="x")
        model = AIUserModel.objects.create(
            user=owner, title="Моя", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m",
        )
        targets = _user_model_health_targets()
        target = next(t for t in targets if t["key"] == f"User_{model.pk}")
        self.assertEqual(target["title"], "Моя — um-target")
        self.assertEqual(target["handler_info"]["title"], target["title"])
        self.assertTrue(callable(target["handler_info"]["handler"]))
