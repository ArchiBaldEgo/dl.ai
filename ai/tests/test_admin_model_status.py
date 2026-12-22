"""Тесты вьюхи «Состояние моделей» (ai/admin/model_status.py)."""

from datetime import date, datetime, timezone as dt_timezone
from types import SimpleNamespace
from unittest.mock import patch

import json

from django.test import RequestFactory, SimpleTestCase

from ai.admin import model_status as view_module
from ai.admin.model_status import (
    _capability_badge,
    _serialize_model_status_rows_for_api,
    _with_capability_badges,
    admin_model_status_refresh_view,
    admin_model_status_state_view,
    admin_model_status_view,
)


class CapabilityBadgeTests(SimpleTestCase):
    def test_badge_states(self):
        self.assertEqual(
            _capability_badge(False, True),
            {"class": "cap-off", "title": "У модели нет"},
        )
        self.assertEqual(
            _capability_badge(True, True),
            {"class": "cap-on", "title": "Есть у модели и реализовано в приложении"},
        )
        self.assertEqual(
            _capability_badge(True, False),
            {
                "class": "cap-on cap-unimplemented",
                "title": "Есть у модели, но в приложении не реализовано",
            },
        )

    def test_with_badges_handles_missing_capabilities(self):
        rows = _with_capability_badges([
            {"key": "NoCaps"},
            {"key": "Vision", "capabilities": {"text": True, "vision": True}},
        ])
        self.assertEqual(rows[0]["cap_classes"]["text"]["class"], "cap-off")
        self.assertEqual(rows[1]["cap_classes"]["vision"]["class"], "cap-on")
        self.assertEqual(rows[1]["cap_classes"]["reasoning"]["class"], "cap-off")


class SerializeModelStatusTests(SimpleTestCase):
    def test_empty_row_uses_defaults(self):
        payload = _serialize_model_status_rows_for_api([{}])
        self.assertEqual(payload, [{
            "key": "",
            "title": "",
            "capabilities": {"text": True, "vision": False, "reasoning": False},
            "cap_classes": {},
            "is_active": False,
            "status_label": "",
            "window_date": "",
            "checked_at_msk": "",
            "is_current_window": False,
            "last_http_code": None,
            "last_http_code_label": "",
            "billing": "",
            "billing_label": "",
        }])

    def test_full_row_preserves_zero_http_code_and_formats_time(self):
        checked = datetime(2026, 1, 2, 9, 3, 4, tzinfo=dt_timezone.utc)
        payload = _serialize_model_status_rows_for_api([{
            "key": "Model",
            "title": "Model title",
            "capabilities": {"text": True, "vision": True, "reasoning": False},
            "cap_classes": {"text": {"class": "cap-on"}},
            "is_active": True,
            "status_label": "Доступна",
            "window_date": date(2026, 1, 2),
            "checked_at": checked,
            "is_current_window": True,
            "last_http_code": 0,
            "last_http_code_label": "0",
            "billing": "free",
            "billing_label": "Бесплатно",
        }])
        row = payload[0]
        self.assertEqual(row["window_date"], "2026-01-02")
        self.assertEqual(row["checked_at_msk"], "02.01.2026 12:03:04")
        self.assertEqual(row["last_http_code"], 0)
        self.assertEqual(row["last_http_code_label"], "0")
        self.assertEqual(row["billing_label"], "Бесплатно")


class AdminModelStatusViewTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def _request(self, method="get", data=None):
        if method == "post":
            request = self.factory.post("/ai/admin/arm/models/", data or {})
        else:
            request = self.factory.get("/ai/admin/arm/models/")
        request.user = SimpleNamespace(is_authenticated=True)
        return request

    @patch.object(view_module, "can_access_model_status", return_value=False)
    def test_view_forbidden(self, _access):
        response = admin_model_status_view(self._request())
        self.assertEqual(response.status_code, 403)

    @patch.object(view_module, "can_access_model_status", return_value=True)
    @patch.object(view_module.ai_admin_site, "each_context", return_value={"site_title": "AI"})
    @patch.object(view_module, "get_model_status_rows", return_value=[{"key": "M"}])
    @patch.object(view_module, "get_health_window_date", return_value=date(2026, 1, 2))
    @patch.object(view_module, "is_model_health_refresh_running", return_value=False)
    def test_view_get_renders_context(self, _running, _window, _rows, _ctx, _access):
        response = admin_model_status_view(self._request())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context_data["title"], "AI: Состояние моделей")
        self.assertEqual(response.context_data["health_window_date"], "02.01.2026")
        self.assertEqual(response.context_data["model_status_rows"][0]["key"], "M")
        self.assertEqual(response.context_data["refresh_message"], "")
        self.assertEqual(response.context_data["refresh_error"], "")

    @patch.object(view_module, "can_access_model_status", return_value=True)
    @patch.object(view_module.ai_admin_site, "each_context", return_value={})
    @patch.object(view_module, "get_model_status_rows", return_value=[])
    @patch.object(view_module, "get_health_window_date", return_value=date(2026, 1, 2))
    @patch.object(view_module, "is_model_health_refresh_running", return_value=True)
    @patch.object(view_module, "trigger_model_health_refresh_async", return_value=True)
    def test_view_post_refresh_started(self, trigger, _running, _window, _rows, _ctx, _access):
        response = admin_model_status_view(self._request("post", {"action": "refresh_models"}))
        self.assertEqual(response.status_code, 200)
        trigger.assert_called_once_with()
        self.assertIn("запущено в фоне", response.context_data["refresh_message"])

    @patch.object(view_module, "can_access_model_status", return_value=True)
    @patch.object(view_module.ai_admin_site, "each_context", return_value={})
    @patch.object(view_module, "get_model_status_rows", return_value=[])
    @patch.object(view_module, "get_health_window_date", return_value=date(2026, 1, 2))
    @patch.object(view_module, "is_model_health_refresh_running", return_value=False)
    @patch.object(view_module, "trigger_model_health_refresh_async", return_value=False)
    def test_view_post_refresh_already_running(self, trigger, _running, _window, _rows, _ctx, _access):
        response = admin_model_status_view(self._request("post", {"action": "refresh_models"}))
        trigger.assert_called_once_with()
        self.assertIn("уже выполняется", response.context_data["refresh_message"])

    @patch.object(view_module, "can_access_model_status", return_value=True)
    @patch.object(view_module.ai_admin_site, "each_context", return_value={})
    @patch.object(view_module, "get_model_status_rows", return_value=[])
    @patch.object(view_module, "get_health_window_date", return_value=date(2026, 1, 2))
    @patch.object(view_module, "is_model_health_refresh_running", return_value=False)
    @patch.object(view_module, "trigger_model_health_refresh_async", side_effect=RuntimeError("boom"))
    def test_view_post_refresh_exception(self, trigger, _running, _window, _rows, _ctx, _access):
        response = admin_model_status_view(self._request("post", {"action": "refresh_models"}))
        trigger.assert_called_once_with()
        self.assertEqual(response.context_data["refresh_message"], "")
        self.assertEqual(
            response.context_data["refresh_error"],
            "Не удалось запустить обновление моделей: boom",
        )

    @patch.object(view_module, "can_access_model_status", return_value=True)
    @patch.object(view_module.ai_admin_site, "each_context", return_value={})
    @patch.object(view_module, "get_model_status_rows", return_value=[])
    @patch.object(view_module, "get_health_window_date", return_value=date(2026, 1, 2))
    @patch.object(view_module, "is_model_health_refresh_running", return_value=False)
    @patch.object(view_module, "trigger_model_health_refresh_async")
    def test_view_post_other_action_does_not_refresh(self, trigger, _running, _window, _rows, _ctx, _access):
        admin_model_status_view(self._request("post", {"action": "other"}))
        trigger.assert_not_called()

    @patch.object(view_module, "can_access_model_status", return_value=False)
    def test_state_forbidden(self, _access):
        response = admin_model_status_state_view(self._request())
        self.assertEqual(response.status_code, 403)

    @patch.object(view_module, "can_access_model_status", return_value=True)
    def test_state_non_get_not_allowed(self, _access):
        response = admin_model_status_state_view(self._request("post"))
        self.assertEqual(response.status_code, 405)

    @patch.object(view_module, "can_access_model_status", return_value=True)
    @patch.object(view_module, "get_model_status_rows", return_value=[{"key": "M"}])
    @patch.object(view_module, "get_health_window_date", return_value=date(2026, 1, 2))
    @patch.object(view_module, "is_model_health_refresh_running", return_value=True)
    @patch.object(view_module, "get_refresh_progress", return_value={
        "status": "running", "completed": "3", "total": "8", "current": "M",
    })
    def test_state_returns_progress_and_rows(self, _progress, _running, _window, _rows, _access):
        response = admin_model_status_state_view(self._request())
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["health_window_date"], "02.01.2026")
        self.assertTrue(payload["refresh_in_progress"])
        self.assertEqual(payload["refresh_progress"], {
            "status": "running", "completed": 3, "total": 8, "current": "M",
        })
        self.assertEqual(payload["model_status_rows"][0]["key"], "M")

    @patch.object(view_module, "can_access_model_status", return_value=True)
    @patch.object(view_module, "get_model_status_rows", return_value=[])
    @patch.object(view_module, "get_health_window_date", return_value=date(2026, 1, 2))
    @patch.object(view_module, "is_model_health_refresh_running", return_value=False)
    @patch.object(view_module, "get_refresh_progress", return_value={})
    def test_state_handles_missing_progress_fields(self, _progress, _running, _window, _rows, _access):
        payload = json.loads(admin_model_status_state_view(self._request()).content)
        self.assertEqual(payload["refresh_progress"], {
            "status": "", "completed": 0, "total": 0, "current": "",
        })

    @patch.object(view_module, "can_access_model_status", return_value=False)
    def test_refresh_forbidden(self, _access):
        response = admin_model_status_refresh_view(self._request("post"))
        self.assertEqual(response.status_code, 403)

    @patch.object(view_module, "can_access_model_status", return_value=True)
    def test_refresh_non_post_not_allowed(self, _access):
        response = admin_model_status_refresh_view(self._request())
        self.assertEqual(response.status_code, 405)

    @patch.object(view_module, "can_access_model_status", return_value=True)
    @patch.object(view_module, "trigger_model_health_refresh_async", return_value=True)
    @patch.object(view_module, "is_model_health_refresh_running", return_value=True)
    def test_refresh_started(self, _running, trigger, _access):
        response = admin_model_status_refresh_view(self._request("post"))
        self.assertEqual(response.status_code, 200)
        trigger.assert_called_once_with()
        payload = json.loads(response.content)
        self.assertTrue(payload["ok"])
        self.assertIn("запущено в фоне", payload["message"])
        self.assertTrue(payload["refresh_in_progress"])

    @patch.object(view_module, "can_access_model_status", return_value=True)
    @patch.object(view_module, "trigger_model_health_refresh_async", return_value=False)
    @patch.object(view_module, "is_model_health_refresh_running", return_value=True)
    def test_refresh_already_running(self, _running, trigger, _access):
        payload = json.loads(admin_model_status_refresh_view(self._request("post")).content)
        trigger.assert_called_once_with()
        self.assertIn("уже выполняется", payload["message"])

    @patch.object(view_module, "can_access_model_status", return_value=True)
    @patch.object(view_module, "trigger_model_health_refresh_async", side_effect=RuntimeError("boom"))
    def test_refresh_exception_returns_500_json(self, _trigger, _access):
        response = admin_model_status_refresh_view(self._request("post"))
        self.assertEqual(response.status_code, 500)
        payload = json.loads(response.content)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["message"], "Не удалось запустить обновление моделей: boom")
