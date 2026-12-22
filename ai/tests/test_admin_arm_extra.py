"""Additional branch-coverage tests for ai/admin/arm.py."""

from __future__ import annotations

import hashlib
import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.http import HttpResponse
from django.test import RequestFactory, TestCase

from ai.models import (
    AIModelTestResult,
    AIModelTestRun,
    ProgrammingLanguage,
    Prompt,
    Task,
    Topic,
)

from .helpers import _AdminViewRequestMixin


class _ArmExtraBase(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.su = self.user_model.objects.create_superuser(
            username="arm-extra-su", password="x", email="a@a.com",
        )
        self.staff = self.user_model.objects.create_user(
            username="arm-extra-staff", password="x", is_staff=True,
        )
        self.plain = self.user_model.objects.create_user(
            username="arm-extra-plain", password="x",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang,
        )

    def _grant_arm_key(self, username="arm-extra-key"):
        user = self.user_model.objects.create_user(
            username=username, password="x",
        )
        group = self._view_as_group(
            f"arm-group-{username}", ["page.admin", "page.arm_solve"],
        )
        group.users.add(user)
        return user


class ArmHelperExtraTests(_ArmExtraBase):
    def test_resolve_session_id_prefers_session_and_falls_back(self):
        from ai.admin.arm import _resolve_session_id

        request = self._admin_request(self.su)
        request.session["external_session_id"] = "  sess-1  "
        with patch("ai.admin.arm.resolve_dl_session_id") as resolve:
            self.assertEqual(_resolve_session_id(request), "sess-1")
        resolve.assert_not_called()

        request.session["external_session_id"] = ""
        with patch(
            "ai.admin.arm.resolve_dl_session_id", return_value="cookie-sid",
        ) as resolve:
            self.assertEqual(_resolve_session_id(request), "cookie-sid")
        resolve.assert_called_once_with(request)

    def test_resolve_active_course_id_uses_user_info_and_session(self):
        from ai.admin.arm import _resolve_active_course_id

        request = self._admin_request(self.su)
        request.user_info = {"courseID": 42}
        self.assertEqual(_resolve_active_course_id(request), (42, ""))

        request = self._admin_request(self.su)
        request.session["external_user_info"] = {"courseID": 43}
        self.assertEqual(_resolve_active_course_id(request), (43, ""))

    def test_resolve_active_course_id_no_session(self):
        from ai.admin.arm import _resolve_active_course_id

        request = self._admin_request(self.su)
        request.session = {}
        with patch("ai.admin.arm._resolve_session_id", return_value=""):
            course_id, error = _resolve_active_course_id(request)
        self.assertIsNone(course_id)
        self.assertIn("Нет DLSID", error)

    def test_resolve_active_course_id_cached_and_error_evicts(self):
        from ai.admin.arm import _resolve_active_course_id
        from ai.core.constants import AI_CACHE_KEY_PREFIX

        request = self._admin_request(self.su)
        digest = hashlib.sha256(b"sess-1").hexdigest()[:32]
        expected_key = f"{AI_CACHE_KEY_PREFIX}:arm_active_course:{digest}"

        with patch("ai.admin.arm._resolve_session_id", return_value="sess-1"), \
                patch(
                    "ai.services.cache_epochs.cached_call",
                    return_value=(1450, ""),
                ), patch("ai.admin.arm.cache.delete") as delete:
            self.assertEqual(_resolve_active_course_id(request), (1450, ""))
        delete.assert_not_called()

        with patch("ai.admin.arm._resolve_session_id", return_value="sess-1"), \
                patch(
                    "ai.services.cache_epochs.cached_call",
                    return_value=(None, "dl error"),
                ), patch("ai.admin.arm.cache.delete") as delete:
            self.assertEqual(
                _resolve_active_course_id(request), (None, "dl error"),
            )
        delete.assert_called_once_with(expected_key)

    def test_resolve_active_course_id_for_session_direct_and_errors(self):
        from ai.admin.arm import _resolve_active_course_id_for_session

        self.assertEqual(
            _resolve_active_course_id_for_session(""),
            (None, "Нет DLSID — требуется авторизация на dl.gsu.by."),
        )

        with patch(
            "ai.auth.external.fetch_external_user_info",
            side_effect=RuntimeError("dl down"),
        ):
            course_id, error = _resolve_active_course_id_for_session("sid")
        self.assertIsNone(course_id)
        self.assertIn("dl down", error)

        with patch(
            "ai.auth.external.fetch_external_user_info",
            return_value={"courseID": 555},
        ) as fetch:
            self.assertEqual(
                _resolve_active_course_id_for_session("sid"), (555, ""),
            )
        fetch.assert_called_once_with("sid")

    def test_resolve_active_course_id_for_session_zero_activates_last_course(self):
        from ai.admin.arm import _resolve_active_course_id_for_session

        task = Task.objects.create(
            node_id=555, name="T", statement="S",
        )
        run = AIModelTestRun.objects.create(
            run_id="c" * 32,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
        )
        AIModelTestResult.objects.create(
            run=run, task=task, model_key="M", model_title="M",
            status="ok", verdict="solved",
        )
        with patch(
            "ai.auth.external.fetch_external_user_info",
            side_effect=[{"courseID": 0}, {"courseID": 777}],
        ), patch(
            "ai.integrations.dl_api_client.ensure_course_session",
        ) as ensure:
            self.assertEqual(
                _resolve_active_course_id_for_session("sid"), (777, ""),
            )
        ensure.assert_called_once_with("sid", 1450, 555)

        with patch(
            "ai.auth.external.fetch_external_user_info",
            side_effect=[{"courseID": 0}, RuntimeError("boom")],
        ), patch(
            "ai.integrations.dl_api_client.ensure_course_session",
        ) as ensure:
            self.assertEqual(
                _resolve_active_course_id_for_session("sid"), (1450, ""),
            )
        ensure.assert_called_once_with("sid", 1450, 555)

    def test_resolve_active_course_id_for_session_zero_without_runs(self):
        from ai.admin.arm import _resolve_active_course_id_for_session

        with patch(
            "ai.auth.external.fetch_external_user_info",
            side_effect=[{"courseID": 0}, {"courseID": 0}],
        ), patch(
            "ai.integrations.dl_api_client.ensure_course_session",
        ) as ensure:
            self.assertEqual(
                _resolve_active_course_id_for_session("sid"), (1450, ""),
            )
        ensure.assert_called_once_with("sid", 1450, 2606747)

    def test_fetch_delta_options_cache_hit_and_miss(self):
        from ai.admin.arm import _fetch_delta_options

        with patch(
            "ai.admin.arm.cache.get", return_value=[{"id": 1}],
        ), patch("ai.integrations.dl_api_client.fetch_deltas") as fetch:
            self.assertEqual(_fetch_delta_options(), [{"id": 1}])
        fetch.assert_not_called()

        with patch("ai.admin.arm.cache.get", return_value=None), \
                patch("ai.admin.arm.cache.set") as cache_set, \
                patch(
                    "ai.integrations.dl_api_client.fetch_deltas",
                    return_value=[{"id": 2}],
                ) as fetch:
            self.assertEqual(_fetch_delta_options(), [{"id": 2}])
        fetch.assert_called_once()
        cache_set.assert_called_once()
        self.assertEqual(cache_set.call_args.args[2], 300)

    def test_resolve_solve_language_branches(self):
        from ai.admin.arm import _resolve_solve_language

        unknown = ProgrammingLanguage.objects.create(
            language_name="UnknownLang",
        )
        self.assertEqual(
            _resolve_solve_language(self.lang.id, ""),
            (self.lang.id, "Pascal", ".pas", ""),
        )
        # Язык без распознанного расширения — берём явное расширение.
        self.assertEqual(
            _resolve_solve_language(unknown.id, ".txt"),
            (unknown.id, "UnknownLang", ".txt", ""),
        )
        # Легаси-путь: только расширение.
        self.assertEqual(
            _resolve_solve_language(None, ".pas"),
            (self.lang.id, "Pascal", ".pas", ""),
        )
        self.assertEqual(
            _resolve_solve_language(None, ".zzz"),
            (None, "", ".zzz", ""),
        )
        self.assertEqual(
            _resolve_solve_language(None, ""),
            (None, "", "", "Не выбран язык программирования."),
        )

    def test_parse_prompt_attempts_branches(self):
        from ai.admin.arm import (
            PROMPT_DEBUG_DEFAULT_ATTEMPTS,
            _parse_prompt_attempts,
        )

        self.assertEqual(
            _parse_prompt_attempts(None), PROMPT_DEBUG_DEFAULT_ATTEMPTS,
        )
        self.assertEqual(
            _parse_prompt_attempts("   "), PROMPT_DEBUG_DEFAULT_ATTEMPTS,
        )
        self.assertEqual(_parse_prompt_attempts("0"), 0)
        self.assertEqual(_parse_prompt_attempts(10), 10)
        self.assertIsNone(_parse_prompt_attempts("-1"))
        self.assertIsNone(_parse_prompt_attempts("11"))
        self.assertIsNone(_parse_prompt_attempts("abc"))
        self.assertIsNone(_parse_prompt_attempts(True))

    def test_run_id_from_request_json_and_form(self):
        from ai.admin.arm import _run_id_from_request

        request = self._admin_request(
            self.su, method="post", path="/x/",
            data=json.dumps({"run_id": "  abc  "}),
            content_type="application/json",
        )
        self.assertEqual(_run_id_from_request(request), "abc")

        request = self._admin_request(
            self.su, method="post", path="/x/", data={"run_id": "form-id"},
        )
        self.assertEqual(_run_id_from_request(request), "form-id")

        request = self._admin_request(
            self.su, method="post", path="/x/",
            data="{bad", content_type="application/json",
        )
        self.assertEqual(_run_id_from_request(request), "")


class ArmRenderPageExtraTests(_ArmExtraBase):
    def _page(self, view, user=None, params=None, snapshot=None,
              latest=None, course=(1450, ""), deltas=None):
        request = self._admin_request(
            user or self.su, path="/ai/admin/arm/solve/", data=params or {},
        )
        with patch(
            "ai.admin.arm.get_arm_run_snapshot",
            return_value=snapshot if snapshot is not None else None,
        ), patch(
            "ai.admin.arm.get_latest_batch_run_snapshot",
            return_value=latest,
        ), patch(
            "ai.admin.arm._resolve_active_course_id", return_value=course,
        ), patch(
            "ai.admin.arm._fetch_delta_options",
            return_value=deltas or [],
        ), patch(
            "ai.admin.arm.get_arm_solve_model_options", return_value=[],
        ):
            return view(request)

    def test_page_access_denied(self):
        from ai.admin.arm import admin_arm_solve_view

        response = self._page(admin_arm_solve_view, user=self.plain)
        self.assertEqual(response.status_code, 403)

    def test_page_prompt_options_and_prompt_debug_mode(self):
        from ai.admin.arm import admin_arm_prompt_debug_view

        direct_lang = ProgrammingLanguage.objects.create(language_name="Python")
        direct_prompt = Prompt.objects.create(
            prompt_name_ru="Прямой", prompt_text_ru="t",
            programming_language=direct_lang,
            mode=Prompt.MODE_SOLVE,
        )
        topic_prompt = Prompt.objects.create(
            prompt_name_ru="Темный", prompt_text_ru="t",
            topic=self.topic, mode=Prompt.MODE_SOLVE,
        )
        Prompt.objects.create(
            prompt_name_ru="Ошибка", prompt_text_ru="t",
            topic=self.topic, mode=Prompt.MODE_FIND_ERROR,
        )
        response = self._page(admin_arm_prompt_debug_view)
        self.assertEqual(response.status_code, 200)
        ctx = response.context_data
        self.assertEqual(ctx["arm_mode"], "prompt_debug")
        self.assertEqual(ctx["title"], "ARM: Отладка промтов")
        self.assertEqual(
            ctx["arm_solve_start_url"], "/ai/admin/arm/prompt-debug/start/",
        )
        self.assertEqual(
            ctx["arm_prompt_debug_skip_url"], "/ai/admin/arm/prompt-debug/skip/",
        )
        by_id = {p["id"]: p for p in ctx["prompt_options"]}
        self.assertNotIn("Ошибка", {p["name"] for p in ctx["prompt_options"]})
        self.assertEqual(by_id[direct_prompt.id]["language_id"], direct_lang.id)
        self.assertEqual(by_id[direct_prompt.id]["language_name"], "Python")
        self.assertEqual(by_id[topic_prompt.id]["language_id"], self.lang.id)
        self.assertEqual(by_id[topic_prompt.id]["language_name"], "Pascal")

    def test_page_active_run_missing_and_failed_snapshots(self):
        from ai.admin.arm import admin_arm_solve_view

        missing = self._page(
            admin_arm_solve_view, params={"run_id": "nope"}, snapshot=None,
        )
        self.assertEqual(
            missing.context_data["error_message"],
            "Процесс не найден или уже завершен",
        )

        failed = self._page(
            admin_arm_solve_view, params={"run_id": "run-1"},
            snapshot={
                "run_id": "run-1", "status": "failed",
                "error_message": "", "results": [{"x": 1}],
                "report": {"per_model": []},
            },
        )
        self.assertEqual(
            failed.context_data["error_message"],
            "Batch solve завершился с ошибкой",
        )
        self.assertEqual(failed.context_data["results"], [{"x": 1}])
        self.assertEqual(
            failed.context_data["report"], {"per_model": []},
        )

        custom = self._page(
            admin_arm_solve_view, params={"run_id": "run-1"},
            snapshot={
                "run_id": "run-1", "status": "failed",
                "error_message": "Своя ошибка", "results": [],
            },
        )
        self.assertEqual(custom.context_data["error_message"], "Своя ошибка")

    def test_page_latest_failed_and_course_error(self):
        from ai.admin.arm import admin_arm_solve_view

        response = self._page(
            admin_arm_solve_view,
            latest={
                "run_id": "old-run", "status": "failed",
                "error_message": "Упал прошлый", "results": [],
            },
            course=(None, "Курс не определён"),
        )
        self.assertTrue(response.context_data["is_previous_run"])
        self.assertEqual(
            response.context_data["error_message"], "Упал прошлый",
        )

        response = self._page(
            admin_arm_solve_view, latest=None, course=(None, "Курс не определён"),
        )
        self.assertFalse(response.context_data["is_previous_run"])
        self.assertEqual(
            response.context_data["error_message"], "Курс не определён",
        )


class ArmLoadTreeExtraTests(_ArmExtraBase):
    def test_access_and_method(self):
        from ai.admin.arm import admin_arm_solve_load_tree_view

        request = self._admin_request(
            self.plain, method="post", path="/ai/admin/arm/solve/load-tree/",
            data=json.dumps({"course_id": 1450}),
            content_type="application/json",
        )
        self.assertEqual(
            admin_arm_solve_load_tree_view(request).status_code, 403,
        )

        request = self._admin_request(
            self.staff, path="/ai/admin/arm/solve/load-tree/",
        )
        self.assertEqual(
            admin_arm_solve_load_tree_view(request).status_code, 405,
        )

    def test_invalid_json_and_course_id(self):
        from ai.admin.arm import admin_arm_solve_load_tree_view

        request = self._admin_request(
            self.su, method="post", path="/ai/admin/arm/solve/load-tree/",
            data="{bad", content_type="application/json",
        )
        response = admin_arm_solve_load_tree_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["message"], "Укажите course_id",
        )

        request = self._admin_request(
            self.su, method="post", path="/ai/admin/arm/solve/load-tree/",
            data=json.dumps({"course_id": "abc"}),
            content_type="application/json",
        )
        self.assertEqual(
            admin_arm_solve_load_tree_view(request).status_code, 400,
        )

    def test_tree_errors_and_stale_message(self):
        from ai.admin.arm import admin_arm_solve_load_tree_view
        from ai.services.dl_course_tree import DlCourseTreeError

        def post(payload):
            request = self._admin_request(
                self.su, method="post", path="/ai/admin/arm/solve/load-tree/",
                data=json.dumps(payload), content_type="application/json",
            )
            return admin_arm_solve_load_tree_view(request)

        with patch(
            "ai.admin.arm.load_course_tree",
            side_effect=DlCourseTreeError("Нет доступа", status_code=403, hint=" hint"),
        ):
            response = post({"course_id": 1450})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            json.loads(response.content)["message"], "Нет доступа hint",
        )

        with patch(
            "ai.admin.arm.load_course_tree", side_effect=RuntimeError("boom"),
        ):
            response = post({"course_id": 1450})
        self.assertEqual(response.status_code, 500)
        self.assertIn("boom", json.loads(response.content)["message"])

        with patch(
            "ai.admin.arm.load_course_tree",
            return_value={"tree": [], "task_count": 0, "stale": True},
        ):
            response = post({"course_id": 1450})
        data = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(data["ok"])
        self.assertEqual(data["message"], "Дерево из кэша (DL недоступен).")


class ArmTaskStatusExtraTests(_ArmExtraBase):
    def _payload_request(self, data, content_type="application/json"):
        if content_type == "application/json":
            return self._admin_request(
                self.staff, method="post", path="/x/",
                data=json.dumps(data), content_type=content_type,
            )
        return self._admin_request(
            self.staff, method="post", path="/x/", data=data,
        )

    def _parse(self, data, max_nodes=10, content_type="application/json"):
        from ai.admin.arm import _parse_task_status_payload

        payload, error = _parse_task_status_payload(
            self._payload_request(data, content_type), max_nodes=max_nodes,
        )
        return payload, error

    def test_parse_json_and_form_payloads(self):
        payload, error = self._parse({
            "course_id": 1450, "language_id": self.lang.id,
            "node_ids": "5, 3,5,2",
        })
        self.assertIsNone(error)
        self.assertEqual(payload["node_ids"], [5, 3, 2])

        payload, error = self._parse({
            "course_id": "1450", "language_id": str(self.lang.id),
            "node_ids": [1, 1, 2],
        }, content_type="application/x-www-form-urlencoded")
        self.assertIsNone(error)
        self.assertEqual(
            payload, {
                "course_id": 1450,
                "language_id": self.lang.id,
                "node_ids": [2],
            },
        )

    def test_parse_validation_errors(self):
        bad_json = self._admin_request(
            self.staff, method="post", path="/x/",
            data="not json", content_type="application/json",
        )
        from ai.admin.arm import _parse_task_status_payload
        payload, error = _parse_task_status_payload(bad_json, max_nodes=10)
        self.assertIsNone(payload)
        self.assertEqual(error.status_code, 400)

        payload, error = self._parse({
            "course_id": 0, "language_id": 1, "node_ids": [1],
        })
        self.assertIsNone(payload)
        self.assertIn("положительными", json.loads(error.content)["message"])

        payload, error = self._parse({
            "course_id": 1450, "language_id": 1, "node_ids": [0],
        })
        self.assertIsNone(payload)
        self.assertIn("node_ids должны", json.loads(error.content)["message"])

        payload, error = self._parse({
            "course_id": 1450, "language_id": 1, "node_ids": [],
        })
        self.assertIsNone(payload)
        self.assertEqual(
            json.loads(error.content)["message"], "node_ids пуст",
        )

        payload, error = self._parse({
            "course_id": 1450, "language_id": 1, "node_ids": [1, 2, 3],
        }, max_nodes=2)
        self.assertIsNone(payload)
        self.assertIn("максимум 2", json.loads(error.content)["message"])

    def test_statuses_endpoint_method_and_access(self):
        from ai.admin.arm import admin_arm_solve_task_statuses_view

        request = self._admin_request(
            self.staff, path="/ai/admin/arm/solve/task-statuses/",
        )
        self.assertEqual(
            admin_arm_solve_task_statuses_view(request).status_code, 405,
        )

        request = self._admin_request(
            self.plain, method="post", path="/x/",
            data=json.dumps({
                "course_id": 1450, "language_id": 1, "node_ids": [1],
            }), content_type="application/json",
        )
        self.assertEqual(
            admin_arm_solve_task_statuses_view(request).status_code, 403,
        )

    def test_refresh_endpoint_access_method_and_error_statuses(self):
        from ai.admin.arm import admin_arm_solve_refresh_task_statuses_view
        from ai.services.task_language_status import TaskStatusRefreshError

        request = self._admin_request(
            self.staff, path="/ai/admin/arm/solve/refresh-task-statuses/",
        )
        self.assertEqual(
            admin_arm_solve_refresh_task_statuses_view(request).status_code, 405,
        )

        request = self._admin_request(
            self.plain, method="post", path="/x/",
            data=json.dumps({
                "course_id": 1450, "language_id": 1, "node_ids": [1],
            }), content_type="application/json",
        )
        self.assertEqual(
            admin_arm_solve_refresh_task_statuses_view(request).status_code, 403,
        )

        def post(user=None):
            request = self._admin_request(
                user or self.staff, method="post",
                path="/ai/admin/arm/solve/refresh-task-statuses/",
                data=json.dumps({
                    "course_id": 1450, "language_id": 1, "node_ids": [1],
                }), content_type="application/json",
            )
            request.session["external_session_id"] = "sid"
            return request

        request = post(self.plain)
        with patch("ai.admin.arm.refresh_statuses") as refresh:
            response = admin_arm_solve_refresh_task_statuses_view(request)
        self.assertEqual(response.status_code, 403)
        refresh.assert_not_called()

        request = post()
        with patch(
            "ai.admin.arm.refresh_statuses", side_effect=ValueError("bad"),
        ):
            response = admin_arm_solve_refresh_task_statuses_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["message"], "bad")

        request = post()
        with patch(
            "ai.admin.arm.refresh_statuses",
            side_effect=TaskStatusRefreshError("DL down"),
        ):
            response = admin_arm_solve_refresh_task_statuses_view(request)
        self.assertEqual(response.status_code, 502)
        self.assertEqual(json.loads(response.content)["message"], "DL down")

    def test_refresh_endpoint_logs_warning_when_slow(self):
        from ai.admin.arm import admin_arm_solve_refresh_task_statuses_view

        request = self._admin_request(
            self.staff, method="post", path="/x/",
            data=json.dumps({
                "course_id": 1450, "language_id": 1, "node_ids": [1],
            }), content_type="application/json",
        )
        request.session["external_session_id"] = "sid"
        expected = {
            "statuses": {1: 1},
            "summary": {},
            "errors": {},
            "extension": "pas",
            "refreshed_at": "now",
        }
        with patch(
            "ai.admin.arm.refresh_statuses", return_value=expected,
        ), patch(
            "ai.admin.arm.time.monotonic", side_effect=[0.0, 31.0],
        ), patch("ai.admin.arm.logger.warning") as warning:
            response = admin_arm_solve_refresh_task_statuses_view(request)
        self.assertEqual(response.status_code, 200)
        warning.assert_called_once()
        self.assertIn("ARM task status refresh", warning.call_args.args[0])


class ArmStartViewExtraTests(_ArmExtraBase):
    def _start(self, payload=None, *, user=None, debug=False, form=None,
               session_id="sid", course=(1450, ""), deltas=None,
               start_result=("run-1", None), snapshot=None):
        from ai.admin.arm import (
            admin_arm_prompt_debug_start_view,
            admin_arm_solve_start_view,
        )

        url = ("/ai/admin/arm/prompt-debug/start/" if debug
               else "/ai/admin/arm/solve/start/")
        if form is not None:
            request = self._admin_request(
                user or self.su, method="post", path=url, data=form,
            )
        else:
            request = self._admin_request(
                user or self.su, method="post", path=url,
                data=json.dumps(payload or {}),
                content_type="application/json",
            )
        with patch(
            "ai.admin.arm._resolve_session_id", return_value=session_id,
        ), patch(
            "ai.admin.arm._resolve_active_course_id", return_value=course,
        ), patch(
            "ai.admin.arm._fetch_delta_options", return_value=deltas or [],
        ), patch(
            "ai.admin.arm.start_batch_solve_run",
            return_value=start_result,
        ) as start_mock, patch(
            "ai.admin.arm.get_arm_run_snapshot",
            return_value=snapshot or {"run_id": "run-1"},
        ):
            view = admin_arm_prompt_debug_start_view if debug else admin_arm_solve_start_view
            response = view(request)
        return response, start_mock, request

    def _payload(self, **extra):
        payload = {
            "node_ids": [101, "102"], "models": ["FakeModel"],
            "language_id": self.lang.id, "arm_topic_id": self.topic.id,
        }
        payload.update(extra)
        return payload

    def test_access_and_method(self):
        response, _, _ = self._start(
            self._payload(), user=self.plain,
        )
        self.assertEqual(response.status_code, 403)

        request = self._admin_request(
            self.staff, path="/ai/admin/arm/solve/start/",
        )
        from ai.admin.arm import admin_arm_solve_start_view
        self.assertEqual(
            admin_arm_solve_start_view(request).status_code, 405,
        )

    def test_prompt_not_solve_mode_rejected(self):
        prompt = Prompt.objects.create(
            prompt_name_ru="Ошибка", prompt_text_ru="t",
            mode=Prompt.MODE_FIND_ERROR,
        )
        response, start, _ = self._start(
            self._payload(prompt_id=prompt.pk),
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("не относится", json.loads(response.content)["message"])
        start.assert_not_called()

    def test_prompt_debug_invalid_attempts_and_no_edit_permission(self):
        prompt = Prompt.objects.create(
            prompt_name_ru="Чужой", prompt_text_ru="t",
            mode=Prompt.MODE_SOLVE, owner=self.su,
        )
        response, _, _ = self._start(
            self._payload(prompt_id=prompt.pk, prompt_attempts="-1"),
            debug=True,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Попыток на пару", json.loads(response.content)["message"])

        arm_key_user = self._grant_arm_key()
        response, start, _ = self._start(
            self._payload(prompt_id=prompt.pk, prompt_attempts=3),
            user=arm_key_user, debug=True,
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Нет прав", json.loads(response.content)["message"])
        start.assert_not_called()

    def test_prompt_debug_forces_flags_off_and_passes_attempts(self):
        response, start, _ = self._start(
            self._payload(
                prompt_attempts=3, record_stats=True,
                save_solutions=True, use_solution_examples=True,
                run_name="debug run",
            ),
            debug=True,
        )
        self.assertEqual(response.status_code, 200)
        kwargs = start.call_args.kwargs
        self.assertEqual(kwargs["run_type"], "prompt_debug")
        self.assertEqual(kwargs["prompt_attempts"], 3)
        self.assertFalse(kwargs["record_stats"])
        self.assertFalse(kwargs["save_solutions"])
        self.assertFalse(kwargs["use_solution_examples"])
        self.assertEqual(kwargs["run_name"], "debug run")

        response, start, _ = self._start(
            self._payload(), debug=True,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(start.call_args.kwargs["prompt_attempts"], 5)

    def test_start_form_fallback_and_topic_name(self):
        prompt = Prompt.objects.create(
            prompt_name_ru="Формный", prompt_text_ru="t",
            mode=Prompt.MODE_SOLVE,
        )
        response, start, _ = self._start(
            form={
                "node_ids": ["101", "102"], "models": ["FakeModel"],
                "language_id": str(self.lang.id),
                "arm_topic_id": str(self.topic.id),
                "prompt_id": str(prompt.pk),
                "dl_test": "1",
                "use_solution_examples": ["0", "1"],
                "run_name": "  form run  ",
            },
        )
        self.assertEqual(response.status_code, 200)
        kwargs = start.call_args.kwargs
        self.assertEqual(kwargs["solve_file_extension"], ".pas")
        self.assertEqual(kwargs["prompt_id"], prompt.pk)
        self.assertEqual(kwargs["prompt_name"], "Формный")
        self.assertEqual(kwargs["topic_id"], self.topic.id)
        self.assertEqual(kwargs["topic_name"], "Массивы")
        self.assertTrue(kwargs["dl_test"])
        self.assertTrue(kwargs["use_solution_examples"])
        self.assertEqual(kwargs["run_name"], "form run")

    def test_start_form_use_solution_examples_checkbox_off(self):
        response, start, _ = self._start(
            form={
                "node_ids": ["101"], "models": ["FakeModel"],
                "language_id": str(self.lang.id),
                "use_solution_examples": ["0"],
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(start.call_args.kwargs["use_solution_examples"])

    def test_start_json_use_solution_examples_false_and_true(self):
        response, start, _ = self._start(
            self._payload(use_solution_examples=False),
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(start.call_args.kwargs["use_solution_examples"])

        response, start, _ = self._start(
            self._payload(use_solution_examples="0"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(start.call_args.kwargs["use_solution_examples"])

        response, start, _ = self._start(self._payload())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(start.call_args.kwargs["use_solution_examples"])

    def test_start_run_name_truncated_and_dl_test_string(self):
        response, start, _ = self._start(
            self._payload(run_name="x" * 250, dl_test="1"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(start.call_args.kwargs["run_name"]), 200)
        self.assertTrue(start.call_args.kwargs["dl_test"])

        response, start, _ = self._start(
            self._payload(dl_test="0"),
        )
        self.assertEqual(response.status_code, 200)
        self.assertFalse(start.call_args.kwargs["dl_test"])

    def test_start_course_id_from_body_skips_resolver(self):
        from ai.admin.arm import admin_arm_solve_start_view

        request = self._admin_request(
            self.su, method="post", path="/ai/admin/arm/solve/start/",
            data=json.dumps(self._payload(course_id=999)),
            content_type="application/json",
        )
        with patch(
            "ai.admin.arm._resolve_session_id", return_value="sid",
        ), patch(
            "ai.admin.arm._resolve_active_course_id",
        ) as resolve, patch(
            "ai.admin.arm._fetch_delta_options", return_value=[],
        ), patch(
            "ai.admin.arm.start_batch_solve_run",
            return_value=("run-1", None),
        ) as start, patch(
            "ai.admin.arm.get_arm_run_snapshot", return_value={},
        ):
            response = admin_arm_solve_start_view(request)
        self.assertEqual(response.status_code, 200)
        resolve.assert_not_called()
        self.assertEqual(start.call_args.kwargs["course_id"], 999)

        request = self._admin_request(
            self.su, method="post", path="/ai/admin/arm/solve/start/",
            data=json.dumps(self._payload(course_id="abc")),
            content_type="application/json",
        )
        with patch(
            "ai.admin.arm._resolve_session_id", return_value="sid",
        ), patch(
            "ai.admin.arm._resolve_active_course_id",
            return_value=(None, "Курс не определён"),
        ), patch(
            "ai.admin.arm._fetch_delta_options", return_value=[],
        ):
            response = admin_arm_solve_start_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["message"], "Курс не определён",
        )

    def test_start_delta_name_and_unknown_list_acceptance(self):
        options = [{
            "id": 48, "name": "DelTA4_NIT0_W10_x64",
            "display_name": "DelTA4 at NIT0 Win10 x64",
        }]
        response, start, _ = self._start(
            self._payload(delta="DelTA4_NIT0_W10_x64"), deltas=options,
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            start.call_args.kwargs["delta"], "DelTA4_NIT0_W10_x64",
        )

        # Пустой список DL: проверять не с чем — значение пропускаем.
        response, start, _ = self._start(
            self._payload(delta="anything"), deltas=[],
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(start.call_args.kwargs["delta"], "anything")

    def test_start_missing_dlsid_and_nodes_and_start_error(self):
        response, start, _ = self._start(
            self._payload(), session_id="",
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Нет DLSID", json.loads(response.content)["message"])
        start.assert_not_called()

        response, start, _ = self._start(
            self._payload(node_ids=["bad"]),
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("ни одной задачи", json.loads(response.content)["message"])
        start.assert_not_called()

        response, start, _ = self._start(
            self._payload(), start_result=(None, ""),
        )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["message"],
            "Не удалось запустить batch solve",
        )


class ArmActionViewsExtraTests(_ArmExtraBase):
    def _get(self, user, path, params=None):
        return self._admin_request(user, path=path, data=params or {})

    def _post_json(self, user, path, payload):
        return self._admin_request(
            user, method="post", path=path,
            data=json.dumps(payload), content_type="application/json",
        )

    def test_status_view_error_contract(self):
        from ai.admin.arm import admin_arm_solve_status_view

        self.assertEqual(
            admin_arm_solve_status_view(
                self._get(self.plain, "/ai/admin/arm/solve/status/"),
            ).status_code, 403,
        )
        request = self._admin_request(
            self.staff, method="post", path="/ai/admin/arm/solve/status/",
        )
        self.assertEqual(admin_arm_solve_status_view(request).status_code, 405)

        request = self._get(self.staff, "/ai/admin/arm/solve/status/")
        response = admin_arm_solve_status_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["message"], "run_id is required",
        )

        request = self._get(
            self.staff, "/ai/admin/arm/solve/status/", {"run_id": "nope"},
        )
        with patch("ai.admin.arm.get_arm_run_snapshot", return_value=None):
            response = admin_arm_solve_status_view(request)
        self.assertEqual(response.status_code, 404)

    def test_cancel_view_contract(self):
        from ai.admin.arm import admin_arm_solve_cancel_view

        path = "/ai/admin/arm/solve/cancel/"
        self.assertEqual(
            admin_arm_solve_cancel_view(self._post_json(self.plain, path, {})).status_code,
            403,
        )
        self.assertEqual(
            admin_arm_solve_cancel_view(self._get(self.staff, path)).status_code,
            405,
        )
        response = admin_arm_solve_cancel_view(self._post_json(self.staff, path, {}))
        self.assertEqual(response.status_code, 400)

        with patch("ai.admin.arm.cancel_arm_run", return_value=False):
            response = admin_arm_solve_cancel_view(
                self._post_json(self.staff, path, {"run_id": "r1"}),
            )
        self.assertEqual(response.status_code, 404)

        with patch("ai.admin.arm.cancel_arm_run", return_value=True) as cancel:
            response = admin_arm_solve_cancel_view(
                self._post_json(self.staff, path, {"run_id": "r1"}),
            )
        self.assertEqual(response.status_code, 200)
        cancel.assert_called_once_with("r1")
        self.assertEqual(
            json.loads(response.content)["message"], "Прерывание запрошено",
        )

    def test_pause_resume_denied_for_plain_user(self):
        from ai.admin.arm import (
            admin_arm_solve_pause_view,
            admin_arm_solve_resume_view,
        )

        for view in (admin_arm_solve_pause_view, admin_arm_solve_resume_view):
            request = self._post_json(
                self.plain, "/ai/admin/arm/solve/pause/", {"run_id": "r1"},
            )
            self.assertEqual(view(request).status_code, 403)

    def test_prompt_debug_skip_view_contract(self):
        from ai.admin.arm import admin_arm_prompt_debug_skip_view

        path = "/ai/admin/arm/prompt-debug/skip/"
        self.assertEqual(
            admin_arm_prompt_debug_skip_view(
                self._post_json(self.plain, path, {}),
            ).status_code, 403,
        )
        self.assertEqual(
            admin_arm_prompt_debug_skip_view(self._get(self.staff, path)).status_code,
            405,
        )
        self.assertEqual(
            admin_arm_prompt_debug_skip_view(
                self._post_json(self.staff, path, {}),
            ).status_code, 400,
        )
        with patch("ai.admin.arm.request_prompt_debug_skip", return_value=0):
            response = admin_arm_prompt_debug_skip_view(
                self._post_json(self.staff, path, {"run_id": "r1"}),
            )
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            json.loads(response.content)["message"],
            "Сейчас нет решаемой пары — пропускать нечего.",
        )
        with patch(
            "ai.admin.arm.request_prompt_debug_skip", return_value=2,
        ), patch(
            "ai.admin.arm.get_arm_run_snapshot", return_value={"run_id": "r1"},
        ):
            response = admin_arm_prompt_debug_skip_view(
                self._post_json(self.staff, path, {"run_id": "r1"}),
            )
        data = json.loads(response.content)
        self.assertEqual(response.status_code, 200)
        self.assertIn("Пропускаем 2 пар", data["message"])
        self.assertEqual(data["run"], {"run_id": "r1"})

    def test_rerun_pairs_denied_and_start_failure(self):
        from ai.admin.arm import admin_arm_solve_rerun_pairs_view

        path = "/ai/admin/arm/solve/rerun-pairs/"
        self.assertEqual(
            admin_arm_solve_rerun_pairs_view(
                self._post_json(self.plain, path, {"run_id": "r1"}),
            ).status_code, 403,
        )
        request = self._post_json(self.staff, path, {"run_id": "r1"})
        request.session["external_session_id"] = "sid"
        with patch(
            "ai.admin.arm.start_batch_rerun_pairs",
            return_value=(None, "Нечего перезапускать", []),
        ):
            response = admin_arm_solve_rerun_pairs_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["message"], "Нечего перезапускать",
        )

        request = self._post_json(self.staff, path, {"run_id": "r1"})
        request.session["external_session_id"] = "sid"
        with patch(
            "ai.admin.arm.start_batch_rerun_pairs",
            return_value=(None, "", []),
        ):
            response = admin_arm_solve_rerun_pairs_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["message"],
            "Не удалось запустить перезапуск",
        )

    def test_report_xlsx_contract_and_running_note(self):
        from ai.admin.arm import admin_arm_solve_report_xlsx_view

        request = self._get(
            self.plain, "/ai/admin/arm/solve/report/r1/xlsx/",
        )
        self.assertEqual(
            admin_arm_solve_report_xlsx_view(request, "r1").status_code, 403,
        )

        request = self._get(self.staff, "/ai/admin/arm/solve/report//xlsx/")
        response = admin_arm_solve_report_xlsx_view(request, "")
        self.assertEqual(response.status_code, 400)

        request = self._get(self.staff, "/ai/admin/arm/solve/report/r1/xlsx/")
        with patch("ai.admin.arm.get_arm_run_snapshot", return_value=None):
            response = admin_arm_solve_report_xlsx_view(request, "r1")
        self.assertEqual(response.status_code, 404)

        with patch(
            "ai.admin.arm.get_arm_run_snapshot",
            return_value={"results": [], "status": "completed"},
        ):
            response = admin_arm_solve_report_xlsx_view(request, "r1")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            json.loads(response.content)["message"], "В прогоне нет результатов",
        )

        snapshot = {
            "results": [{"node_id": 1}],
            "status": "running",
            "total_pairs": 2,
            "completed_pairs": 1,
        }
        with patch(
            "ai.admin.arm.get_arm_run_snapshot", return_value=snapshot,
        ), patch(
            "ai.admin.request_logs._arm_results_xlsx_response",
            return_value=HttpResponse(b"xlsx"),
        ) as xlsx:
            response = admin_arm_solve_report_xlsx_view(request, "r1")
        self.assertEqual(response.status_code, 200)
        note = xlsx.call_args.kwargs["note"]
        self.assertIn("ВНИМАНИЕ", note)
        self.assertIn("(1 из 2)", note)

    def test_result_body_missing_session_and_fetch_failure(self):
        from ai.admin.arm import admin_arm_solve_result_body_view

        run = AIModelTestRun.objects.create(
            run_id="b" * 32,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
        )
        result = AIModelTestResult.objects.create(
            run=run, model_key="M", model_title="M",
            status="error", verdict="failed", dl_queue_id=77,
            dl_comment="не пройден тест", dl_test_data=None,
            code="x",
        )
        request = self._admin_request(
            self.staff,
            path=f"/ai/admin/arm/solve/result/{result.id}/body/",
        )
        with patch("ai.admin.arm._resolve_session_id", return_value=""), \
                patch(
                    "ai.admin.arm.fetch_failed_test_data",
                ) as fetch:
            response = admin_arm_solve_result_body_view(request, result.id)
        self.assertEqual(response.status_code, 200)
        fetch.assert_not_called()
        self.assertEqual(
            json.loads(response.content)["result"]["dl_test_data"], [],
        )

        request = self._admin_request(
            self.staff,
            path=f"/ai/admin/arm/solve/result/{result.id}/body/",
        )
        with patch(
            "ai.admin.arm._resolve_session_id", return_value="sid",
        ), patch(
            "ai.admin.arm.fetch_failed_test_data",
            side_effect=RuntimeError("boom"),
        ), patch("ai.admin.arm.logger.exception"):
            response = admin_arm_solve_result_body_view(request, result.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response.content)["result"]["dl_test_data"], [],
        )
