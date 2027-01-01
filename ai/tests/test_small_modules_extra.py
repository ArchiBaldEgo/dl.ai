# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

import importlib.util
from io import StringIO
import unittest
from unittest.mock import MagicMock, patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase

from ai.tests.helpers import _AdminViewRequestMixin  # noqa: F401


class RoutingTests(SimpleTestCase):
    def test_websocket_routes_and_application(self):
        from ai import routing

        self.assertEqual(len(routing.websocket_urlpatterns), 1)
        self.assertIsNotNone(routing.application)


class AdminAppsReexportTests(SimpleTestCase):
    def test_reexport_app_settings_admin(self):
        from ai.admin.apps import AIAppSettingsAdmin
        from ai.admin.models import AIAppSettingsAdmin as Canonical

        self.assertIs(AIAppSettingsAdmin, Canonical)


@unittest.skipUnless(importlib.util.find_spec("apscheduler"), "apscheduler not installed")
class SchedulerCommandTests(SimpleTestCase):
    def test_handle_adds_weekly_job_and_starts(self):
        from ai.management.commands import scheduler

        fake_scheduler = MagicMock()
        with patch.object(scheduler, "BlockingScheduler", return_value=fake_scheduler) as cls:
            out = StringIO()
            cmd = scheduler.Command(stdout=out)
            cmd.handle()
        cls.assert_called_once()
        job_ids = [call.kwargs.get("id") for call in fake_scheduler.add_job.call_args_list]
        self.assertEqual(len(job_ids), 2)
        self.assertIn("prompt_translations", job_ids)
        self.assertIn("weekly", job_ids)
        fake_scheduler.start.assert_called_once()
        self.assertIn("APScheduler started", out.getvalue())

    def test_handle_shuts_down_on_interrupt(self):
        from ai.management.commands import scheduler

        fake_scheduler = MagicMock()
        fake_scheduler.start.side_effect = KeyboardInterrupt
        with patch.object(scheduler, "BlockingScheduler", return_value=fake_scheduler):
            scheduler.Command(stdout=StringIO()).handle()
        fake_scheduler.shutdown.assert_called_once()

    def test_weekly_calls_send_tasks_notifications(self):
        from ai.management.commands import scheduler

        with patch("ai.admin.emails.funcs.send_tasks_notifications") as send:
            scheduler.weekly()
        send.assert_called_once()


class CheckModelsHealthCommandTests(SimpleTestCase):
    def _run(self, **opts):
        out = StringIO()
        call_command("check_models_health", stdout=out, **opts)
        return out.getvalue()

    def test_force_blocked_while_running(self):
        with patch("ai.management.commands.check_models_health.is_model_health_refresh_running", return_value=True):
            out = self._run(force=True)
        self.assertIn("already running", out)

    def test_success_prints_details_and_rows(self):
        details = [
            {"key": "k", "title": None, "last_http_code": None, "is_available": False,
             "response_time_ms": None, "last_message": "x" * 250 + "\nline"},
        ]

        def fake_run(force, on_model_checked):
            on_model_checked(details[0])
            return 1

        rows = [{"title": "Model", "status_label": "OK"}]
        with patch("ai.management.commands.check_models_health.run_model_health_check", side_effect=fake_run), \
                patch("ai.management.commands.check_models_health.get_model_status_rows", return_value=rows):
            out = self._run()
        self.assertIn("HTTP — | FAIL | —", out)
        self.assertIn("…", out)
        self.assertIn("Model: OK", out)
        self.assertIn("completed", out)

    def test_already_up_to_date_and_no_rows(self):
        with patch("ai.management.commands.check_models_health.run_model_health_check", return_value=0), \
                patch("ai.management.commands.check_models_health.get_model_status_rows", return_value=[]):
            out = self._run()
        self.assertIn("already up-to-date", out)
        self.assertIn("No model status data found", out)

    def test_failure_raises_command_error(self):
        with patch("ai.management.commands.check_models_health.run_model_health_check", side_effect=RuntimeError("boom")):
            with self.assertRaises(CommandError):
                self._run()

    def test_detail_with_code_and_time(self):
        from ai.management.commands.check_models_health import Command

        out = StringIO()
        Command(stdout=out)._print_model_detail({
            "key": "k", "last_http_code": 200, "is_available": True,
            "response_time_ms": 12, "last_message": "ok",
        })
        self.assertIn("HTTP 200 | OK | 12ms | ok", out.getvalue())
