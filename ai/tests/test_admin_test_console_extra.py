"""Additional branch-coverage tests for ai/admin/test_console.py."""

from __future__ import annotations

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from ai.admin import test_console
from ai.models import AIAccessGroup, AIAdminGroupPermission


class TestConsoleExtraTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="tc_extra_su", password="x",
        )

    def _user_with_keys(self, username, keys):
        group = AIAccessGroup.objects.create(name=f"g-{username}")
        for key in keys:
            perm, _ = AIAdminGroupPermission.objects.get_or_create(
                key=key, defaults={"label": key, "section": key.split(".")[0]},
            )
            group.permissions.add(perm)
        user = get_user_model().objects.create_user(username=username, password="x")
        group.users.add(user)
        return user

    def _get(self, path, data=None, user=None):
        request = self.factory.get(path, data or {})
        request.user = user or self.superuser
        request.session = {}
        return request

    def _post(self, path, data=None, user=None):
        request = self.factory.post(path, data or {})
        request.user = user or self.superuser
        request.session = {}
        return request

    def test_page_view_forbidden_without_key(self):
        plain = get_user_model().objects.create_user(username="tc_plain", password="x")
        response = test_console.admin_test_console_view(self._get("/", user=plain))
        self.assertEqual(response.status_code, 403)

    def test_page_view_with_run_id_found_and_missing(self):
        with patch.object(
            test_console, "get_test_run_snapshot",
            return_value={"run_id": "r1", "status": "running"},
        ) as snapshot:
            response = test_console.admin_test_console_view(
                self._get("/", {"run_id": " r1 "}),
            )
        snapshot.assert_called_once_with("r1")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context_data["active_run_id"], "r1")
        self.assertEqual(response.context_data["active_run_snapshot"]["run_id"], "r1")
        self.assertEqual(response.context_data["error_message"], "")

        with patch.object(test_console, "get_test_run_snapshot", return_value=None):
            response = test_console.admin_test_console_view(
                self._get("/", {"run_id": "gone"}),
            )
        self.assertEqual(response.context_data["active_run_snapshot"], {})
        self.assertIn("не найден", response.context_data["error_message"])

    def test_page_view_without_run_id_and_with_no_latest(self):
        with patch.object(
            test_console, "get_latest_run_snapshot", return_value=None,
        ) as latest:
            response = test_console.admin_test_console_view(self._get("/"))
        latest.assert_called_once_with(self.superuser.id)
        self.assertEqual(response.context_data["active_run_snapshot"], {})
        self.assertEqual(response.context_data["active_run_id"], "")

    def test_page_view_latest_snapshot_without_run_id_key(self):
        snapshot = {"status": "completed"}
        with patch.object(
            test_console, "get_latest_run_snapshot", return_value=snapshot,
        ):
            response = test_console.admin_test_console_view(self._get("/"))
        self.assertEqual(response.context_data["active_run_snapshot"], snapshot)
        self.assertEqual(response.context_data["active_run_id"], "")

    def test_start_view_forbidden_without_page_or_action_key(self):
        plain = get_user_model().objects.create_user(username="start_plain", password="x")
        response = test_console.admin_test_console_start_view(
            self._post("/start/", user=plain),
        )
        self.assertEqual(response.status_code, 403)

        viewer = self._user_with_keys("start_viewer", ["page.admin", "page.test_console"])
        response = test_console.admin_test_console_start_view(
            self._post("/start/", user=viewer),
        )
        self.assertEqual(response.status_code, 403)

    def test_start_view_requires_post(self):
        with patch.object(test_console, "can_access_test_console", return_value=True), \
                patch.object(test_console, "user_has_key", return_value=True):
            response = test_console.admin_test_console_start_view(self._get("/start/"))
        self.assertEqual(response.status_code, 405)

    def test_start_view_failure_and_fallback_message(self):
        with patch.object(test_console, "can_access_test_console", return_value=True), \
                patch.object(test_console, "user_has_key", return_value=True), \
                patch.object(test_console, "start_test_run", return_value=(None, "boom")):
            response = test_console.admin_test_console_start_view(self._post("/start/"))
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content), {"ok": False, "message": "boom"})

        with patch.object(test_console, "can_access_test_console", return_value=True), \
                patch.object(test_console, "user_has_key", return_value=True), \
                patch.object(test_console, "start_test_run", return_value=(None, "")):
            response = test_console.admin_test_console_start_view(self._post("/start/"))
        self.assertEqual(
            json.loads(response.content)["message"],
            "Не удалось запустить прогон",
        )

    def test_start_view_success_payload(self):
        snapshot = {"run_id": "abc", "status": "running"}
        with patch.object(test_console, "can_access_test_console", return_value=True), \
                patch.object(test_console, "user_has_key", return_value=True), \
                patch.object(test_console, "start_test_run", return_value=("abc", "")) as start, \
                patch.object(test_console, "get_test_run_snapshot", return_value=snapshot):
            response = test_console.admin_test_console_start_view(self._post("/start/"))
        start.assert_called_once_with(self.superuser.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {
            "ok": True, "run_id": "abc", "run": snapshot,
        })

    def test_status_view_branches(self):
        plain = get_user_model().objects.create_user(username="status_plain", password="x")
        self.assertEqual(
            test_console.admin_test_console_status_view(self._get("/status/", user=plain)).status_code,
            403,
        )
        self.assertEqual(
            test_console.admin_test_console_status_view(self._post("/status/")).status_code,
            405,
        )

        for params in ({}, {"run_id": "   "}):
            response = test_console.admin_test_console_status_view(
                self._get("/status/", params),
            )
            self.assertEqual(response.status_code, 400)
            self.assertIn("run_id", json.loads(response.content)["message"])

        with patch.object(test_console, "get_test_run_snapshot", return_value=None):
            response = test_console.admin_test_console_status_view(
                self._get("/status/", {"run_id": "x"}),
            )
        self.assertEqual(response.status_code, 404)

        snapshot = {"run_id": "x", "status": "completed"}
        with patch.object(test_console, "get_test_run_snapshot", return_value=snapshot):
            response = test_console.admin_test_console_status_view(
                self._get("/status/", {"run_id": " x "}),
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {"ok": True, "run": snapshot})

    def test_logs_view_branches(self):
        plain = get_user_model().objects.create_user(username="logs_plain", password="x")
        self.assertEqual(
            test_console.admin_test_console_logs_view(self._get("/logs/", user=plain)).status_code,
            403,
        )
        self.assertEqual(
            test_console.admin_test_console_logs_view(self._post("/logs/")).status_code,
            405,
        )
        with patch.object(test_console, "list_disk_logs", return_value=[{"filename": "a.log"}]):
            response = test_console.admin_test_console_logs_view(self._get("/logs/"))
        self.assertEqual(
            json.loads(response.content), {"ok": True, "logs": [{"filename": "a.log"}]},
        )

    def test_log_view_branches(self):
        plain = get_user_model().objects.create_user(username="log_plain", password="x")
        self.assertEqual(
            test_console.admin_test_console_log_view(self._get("/view/", user=plain)).status_code,
            403,
        )
        self.assertEqual(
            test_console.admin_test_console_log_view(self._post("/view/")).status_code,
            405,
        )

        with patch.object(test_console, "read_disk_log", return_value=None) as reader:
            response = test_console.admin_test_console_log_view(
                self._get("/view/", {"filename": "  "}),
            )
        reader.assert_called_once_with("")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content)["message"], "Лог не найден")

        with patch.object(test_console, "read_disk_log", return_value="content") as reader:
            response = test_console.admin_test_console_log_view(
                self._get("/view/", {"filename": "test_console_x.log"}),
            )
        reader.assert_called_once_with("test_console_x.log")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {
            "ok": True, "filename": "test_console_x.log", "content": "content",
        })

        with patch.object(test_console, "read_disk_log", return_value="line1\nline2"):
            response = test_console.admin_test_console_log_view(
                self._get("/view/", {"filename": "test_console_x.log", "download": "1"}),
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        self.assertEqual(
            response["Content-Disposition"],
            'attachment; filename="test_console_x.log"',
        )
        self.assertEqual(response.content, b"line1\nline2")
