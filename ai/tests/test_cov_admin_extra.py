"""Coverage tests for remaining branches in admin helper modules."""

from __future__ import annotations

import json
from datetime import datetime, timezone as dt_timezone
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db.models import Q
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.utils import timezone

from ai.models import (
    AIDLApiRequest,
    AIModelTestResult,
    AIModelTestRun,
    AIRequestLog,
    AIUserModel,
    ExternalDLAccount,
    FindErrorImportBatch,
    ProgrammingLanguage,
    Prompt,
    PromptLabRun,
    Task,
    Topic,
)
from ai.admin.permissions import can_access_token_usage
from ai.admin.search import UniversalUserSearchMixin
from ai.admin.site import ai_admin_site
from ai.admin.tokens import _annotate_averages
from ai.admin.my_prompt import is_mine_only_request

from .helpers import _AdminViewRequestMixin, make_prompt_developer


# ── ai/admin/request_logs.py ──────────────────────────────────────────────


class RequestLogDisplayCoverageTests(SimpleTestCase):
    def test_lab_status_fallback_and_datetime_formatting(self):
        from ai.admin.request_logs import _format_moscow_datetime, lab_run_status_class

        self.assertEqual(lab_run_status_class("failed"), "ai-recent-logs-err")
        self.assertEqual(_format_moscow_datetime(None), "—")
        value = datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt_timezone.utc)
        self.assertEqual(_format_moscow_datetime(value), "02.01.2026:06:04:05")

    def test_admin_display_methods_and_missing_url(self):
        from ai.admin.request_logs import AIRequestLogAdmin

        model_admin = AIRequestLogAdmin(AIRequestLog, ai_admin_site)
        value = datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt_timezone.utc)
        obj = SimpleNamespace(
            sent_at=value,
            received_at=None,
            task_node_id=9001,
            task_name="Задача",
            course_id=None,
        )
        self.assertEqual(model_admin.sent_at_display(obj), "02.01.2026:06:04:05")
        self.assertEqual(model_admin.received_at_display(obj), "—")
        with patch("ai.admin.request_logs.dl_task_url", return_value=None):
            self.assertEqual(model_admin.task_display(obj), "Задача")

    def test_build_batch_log_snapshot_without_run_id(self):
        from ai.admin.request_logs import _build_batch_log_snapshot

        log = SimpleNamespace(batch_run_id="", message="plain")
        self.assertIsNone(_build_batch_log_snapshot(log))


class RequestLogAdminQuerysetTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.superuser = self.user_model.objects.create_superuser(
            username="cov_rl_super", password="x", email="cov_rl@example.com",
        )
        self.developer = self.user_model.objects.create_user(
            username="cov_rl_dev", password="x",
        )
        make_prompt_developer(self.developer)
        self.own = AIRequestLog.objects.create(
            user=self.developer, source="chat", mode="chat", message="own",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        self.foreign = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat", message="foreign",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )

    def test_queryset_scope_and_read_only_permissions(self):
        from ai.admin.request_logs import AIRequestLogAdmin

        request = self.factory.get("/ai/admin/ai/request_log/")
        request.user = self.developer
        model_admin = AIRequestLogAdmin(AIRequestLog, ai_admin_site)
        queryset = model_admin.get_queryset(request)
        self.assertEqual(
            list(queryset.values_list("pk", flat=True)),
            [self.own.pk],
        )
        self.assertFalse(model_admin.has_add_permission(request))
        self.assertFalse(model_admin.has_change_permission(request))


class RequestLogBuilderCoverageTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="cov_rl_builder", password="x", email="cov_rl_b@example.com",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang,
        )

    def _request(self, user=None):
        request = self.factory.get("/x/")
        request.user = user or self.superuser
        request.session = {}
        return request

    def test_batch_rows_use_run_topic_and_prompt(self):
        from ai.admin.request_logs import build_batch_rows_for_logs

        run_id = "a" * 32
        AIModelTestRun.objects.create(
            run_id=run_id,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_RUNNING,
            topic_name="Тема запуска",
            prompt_id=77,
            prompt_name="Промпт запуска",
        )
        log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message=f"Batch solve run {run_id}", batch_run_id=run_id,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        rows = build_batch_rows_for_logs(self._request(), [log])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["topics"], ["Тема запуска"])
        self.assertEqual(row["prompts"], [{"id": 77, "name": "Промпт запуска"}])
        self.assertEqual(row["topics_display"], "Тема запуска")
        self.assertEqual(row["prompt_display"], "Промпт запуска")

    def test_lab_rows_course_id_and_missing_run(self):
        from ai.admin.request_logs import build_lab_rows_for_logs

        batch_ok = FindErrorImportBatch.objects.create(params={"course_id": "1450"})
        batch_bad = FindErrorImportBatch.objects.create(params={"course_id": "bad"})
        run_ok_id = "b" * 32
        run_bad_id = "c" * 32
        PromptLabRun.objects.create(
            run_id=run_ok_id, status=PromptLabRun.STATUS_COMPLETED,
            import_batch=batch_ok, language_name="Pascal",
            topic_name="Массивы", prompt_name="Промпт", case_count=1,
        )
        PromptLabRun.objects.create(
            run_id=run_bad_id, status=PromptLabRun.STATUS_COMPLETED,
            import_batch=batch_bad, language_name="Pascal",
            topic_name="Массивы", prompt_name="Промпт", case_count=1,
        )
        log_ok = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="find_error_batch",
            message="lab ok", lab_run_id=run_ok_id,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        log_bad = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="find_error_batch",
            message="lab bad", lab_run_id=run_bad_id,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        plain = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="find_error_batch",
            message="lab plain", lab_run_id="",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        rows = build_lab_rows_for_logs(self._request(), [log_ok, log_bad, plain])
        by_id = {row["id"]: row for row in rows}
        self.assertEqual(by_id[log_ok.pk]["course_id"], 1450)
        self.assertIsNone(by_id[log_bad.pk]["course_id"])
        self.assertNotIn(plain.pk, by_id)

    def test_recent_batch_rows_legacy_loop_skip_and_break(self):
        from ai.admin.request_logs import build_recent_batch_rows

        class FakeQS:
            def __init__(self, items):
                self._items = items

            def filter(self, *args, **kwargs):
                return self

            def exclude(self, *args, **kwargs):
                return self

            def order_by(self, *args, **kwargs):
                return self

            def __getitem__(self, key):
                return self._items[key]

            def __iter__(self):
                return iter(self._items)

        modern = SimpleNamespace(pk=1)
        duplicate = SimpleNamespace(pk=1)
        legacy = SimpleNamespace(pk=2)
        extra = SimpleNamespace(pk=3)
        all_mock = MagicMock(side_effect=[
            FakeQS([modern]),
            FakeQS([duplicate, legacy, extra]),
        ])
        fake_log_model = SimpleNamespace(
            objects=SimpleNamespace(all=all_mock),
        )
        request = SimpleNamespace(user=self.superuser)
        with patch("ai.admin.request_logs.AIRequestLog", fake_log_model), patch(
            "ai.admin.request_logs.build_batch_rows_for_logs", return_value=[],
        ) as build_mock:
            data = build_recent_batch_rows(request, limit=2)
        build_mock.assert_called_once()
        passed_logs = build_mock.call_args.args[1]
        self.assertEqual([log.pk for log in passed_logs], [1, 2])
        self.assertEqual(data["recent_batch_runs"], [])


class RequestLogViewsCoverageTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.superuser = self.user_model.objects.create_superuser(
            username="cov_rl_views", password="x", email="cov_rl_v@example.com",
        )
        self.normal = self.user_model.objects.create_user(
            username="cov_rl_user", password="x",
        )
        self.log = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat",
            message="hello", model_names=["ModelKey"],
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )

    def test_forbidden_log_views(self):
        from ai.admin.request_logs import (
            admin_lab_counters_view,
            admin_lab_snapshot_view,
            admin_request_log_detail_view,
            admin_request_logs_counters_view,
            admin_request_logs_view,
        )

        request = self._admin_request(self.normal, path="/ai/admin/ai/request_logs/")
        self.assertEqual(admin_lab_snapshot_view(request, self.log.pk).status_code, 403)
        self.assertEqual(admin_lab_counters_view(request).status_code, 403)
        self.assertEqual(admin_request_logs_counters_view(request).status_code, 403)
        self.assertEqual(admin_request_logs_view(request).status_code, 403)
        self.assertEqual(
            admin_request_log_detail_view(request, self.log.pk).status_code, 403,
        )

    def test_counters_cache_miss_sets_payload(self):
        from ai.admin.request_logs import admin_request_logs_counters_view

        run_id = "d" * 32
        AIModelTestRun.objects.create(
            run_id=run_id, status=AIModelTestRun.STATUS_COMPLETED,
        )
        AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message=f"Batch solve run {run_id}", batch_run_id=run_id,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        request = self._admin_request(
            self.superuser,
            path="/ai/admin/ai/request_logs/counters/",
            data={"run_ids": run_id},
        )
        with patch("ai.services.cache_epochs.perf_cache_ttl", return_value=5), patch(
            "ai.services.cache_epochs.cache_key", return_value="counter-key",
        ), patch("django.core.cache.cache.get", return_value=None), patch(
            "django.core.cache.cache.set",
        ) as set_mock:
            response = admin_request_logs_counters_view(request)
        self.assertEqual(response.status_code, 200)
        set_mock.assert_called_once()
        key, payload, ttl = set_mock.call_args.args
        self.assertEqual(key, "counter-key")
        self.assertEqual(ttl, 5)
        self.assertTrue(payload["ok"])

    def test_model_filter_user_model_branch(self):
        from ai.admin.request_logs import _model_filter_q

        owner = self.user_model.objects.create_user(username="cov_um_owner", password="x")
        model = AIUserModel.objects.create(
            user=owner, title="Личная модель",
            provider=AIUserModel.PROVIDER_OPENAI, model_id="m",
        )
        q = _model_filter_q(f"User_{model.pk}")
        self.assertIn(("model_names__contains", [f"User_{model.pk}"]), q.children)
        self.assertIn(("model_names__contains", [model.title]), q.children)

    def test_logs_view_model_filter_and_empty_param(self):
        from ai.admin.request_logs import admin_request_logs_view

        request = self._admin_request(
            self.superuser, path="/ai/admin/ai/request_logs/",
            data={"model": "ModelKey", "blank": ""},
        )
        with patch(
            "ai.admin.request_logs._model_filter_q",
            return_value=Q(pk=self.log.pk),
        ):
            response = admin_request_logs_view(request)
        self.assertEqual(response.status_code, 200)
        rows = response.context_data["rows"]
        self.assertEqual([entry["row"]["id"] for entry in rows], [self.log.pk])

    def test_xlsx_missing_log_and_missing_run(self):
        from ai.admin.request_logs import admin_request_log_xlsx_view

        request = self._admin_request(
            self.superuser, path="/ai/admin/ai/request_logs/999999/xlsx/",
        )
        self.assertEqual(admin_request_log_xlsx_view(request, 999999).status_code, 404)

        run_id = "e" * 32
        batch_log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message=f"Batch solve run {run_id}", batch_run_id=run_id,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        request = self._admin_request(
            self.superuser,
            path=f"/ai/admin/ai/request_logs/{batch_log.pk}/xlsx/",
        )
        response = admin_request_log_xlsx_view(request, batch_log.pk)
        self.assertEqual(response.status_code, 404)
        self.assertIn(
            "Прогон ARM не найден",
            json.loads(response.content)["error"],
        )

    def test_resend_title_fallback(self):
        from ai.admin.request_logs import resend_request_view

        log = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat",
            message="hello", model_names=["Model Title"],
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        request = self._admin_request(
            self.superuser, method="post",
            path=f"/ai/admin/ai/request_logs/{log.pk}/resend/",
        )
        handler_info = {
            "ModelKey": {"title": "Model Title", "handler": object()},
        }
        with patch(
            "ai.admin.request_logs.get_runtime_model_handlers",
            return_value=handler_info,
        ), patch(
            "asgiref.sync.async_to_sync",
            return_value=lambda msg, cid: ("ответ", 1, False, False, 0),
        ):
            response = resend_request_view(request, log.pk)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["success"])

    def test_task_text_raw_refetch_error_is_ignored(self):
        from ai.admin.request_logs import (
            DLApiError,
            admin_request_log_task_text_view,
        )

        request = self._admin_request(
            self.superuser, path="/x/", data={"node_id": "9876001"},
        )
        with patch(
            "ai.admin.request_logs._resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.admin.request_logs.fetch_task_info",
            side_effect=[{"statement": "", "name": ""}, DLApiError("boom")],
        ):
            response = admin_request_log_task_text_view(request)
        self.assertEqual(response.status_code, 404)

    def _batch_log(self, run_id, **kwargs):
        return AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message=f"Batch solve run {run_id}", batch_run_id=run_id,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
            **kwargs,
        )

    def test_rerun_forbidden_and_no_run_id(self):
        from ai.admin.request_logs import _rerun_arm_batch

        request = self.factory.post("/x/")
        request.user = self.normal
        response = _rerun_arm_batch(request, SimpleNamespace(batch_run_id="", message="plain"))
        self.assertEqual(response.status_code, 403)

        request = self.factory.post("/x/")
        request.user = self.superuser
        response = _rerun_arm_batch(request, SimpleNamespace(batch_run_id="", message="plain"))
        self.assertEqual(response.status_code, 400)

    def test_rerun_missing_nodes_and_models(self):
        from ai.admin.request_logs import _rerun_arm_batch

        run_no_nodes_id = "1" * 32
        run_no_nodes = AIModelTestRun.objects.create(
            run_id=run_no_nodes_id, status=AIModelTestRun.STATUS_COMPLETED,
        )
        AIModelTestResult.objects.create(
            run=run_no_nodes, task=None, model_key="M1",
            model_title="Model", file_extension_snapshot=".pas",
        )
        log_no_nodes = self._batch_log(run_no_nodes_id)
        request = self.factory.post("/x/")
        request.user = self.superuser
        response = _rerun_arm_batch(request, log_no_nodes)
        self.assertEqual(response.status_code, 400)
        self.assertIn("задач", json.loads(response.content)["error"])

        task = Task.objects.create(node_id=8701, name="Задача")
        run_no_models_id = "2" * 32
        run_no_models = AIModelTestRun.objects.create(
            run_id=run_no_models_id, status=AIModelTestRun.STATUS_COMPLETED,
        )
        AIModelTestResult.objects.create(
            run=run_no_models, task=task, model_key="",
            model_title="Model", file_extension_snapshot=".pas",
        )
        log_no_models = self._batch_log(run_no_models_id)
        request = self.factory.post("/x/")
        request.user = self.superuser
        response = _rerun_arm_batch(request, log_no_models)
        self.assertEqual(response.status_code, 400)
        self.assertIn("моделей", json.loads(response.content)["error"])

    def test_rerun_prompt_lookup_success_and_exception(self):
        from ai.admin.request_logs import _rerun_arm_batch

        lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        topic = Topic.objects.create(topic_name_ru="Тема", programming_language=lang)
        prompt = Prompt.objects.create(
            topic=topic, programming_language=lang,
            prompt_name_ru="Мой промпт", prompt_text_ru="текст",
        )
        task = Task.objects.create(node_id=8702, name="Задача")
        run_id = "3" * 32
        run = AIModelTestRun.objects.create(
            run_id=run_id, status=AIModelTestRun.STATUS_COMPLETED,
            prompt_id=prompt.pk,
        )
        AIModelTestResult.objects.create(
            run=run, task=task, model_key="M1",
            model_title="Model", file_extension_snapshot=".pas",
        )
        log = self._batch_log(run_id)
        request = self.factory.post("/x/")
        request.user = self.superuser
        with patch(
            "ai.admin.request_logs._resolve_dl_session_id", return_value="",
        ):
            response = _rerun_arm_batch(request, log)
        self.assertEqual(response.status_code, 400)
        self.assertIn("DLSID", json.loads(response.content)["error"])

        run.prompt_id = 987654321
        run.save(update_fields=["prompt_id"])
        with patch(
            "ai.admin.request_logs._resolve_dl_session_id", return_value="",
        ):
            response = _rerun_arm_batch(request, log)
        self.assertEqual(response.status_code, 400)
        self.assertIn("DLSID", json.loads(response.content)["error"])

    def test_rerun_start_failure(self):
        from ai.admin.request_logs import _rerun_arm_batch

        task = Task.objects.create(node_id=8703, name="Задача")
        run_id = "4" * 32
        run = AIModelTestRun.objects.create(
            run_id=run_id, status=AIModelTestRun.STATUS_COMPLETED,
        )
        AIModelTestResult.objects.create(
            run=run, task=task, model_key="M1",
            model_title="Model", file_extension_snapshot=".pas",
        )
        log = self._batch_log(run_id)
        request = self.factory.post("/x/")
        request.user = self.superuser
        with patch(
            "ai.admin.request_logs._resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.runners.arm_runner.start_batch_solve_run",
            return_value=(None, "не вышло"),
        ):
            response = _rerun_arm_batch(request, log)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["error"], "не вышло")

    def test_rerun_view_forbidden_and_delegates(self):
        from ai.admin.request_logs import rerun_arm_batch_view

        request = self.factory.post(f"/x/{self.log.pk}/rerun/")
        request.user = self.normal
        self.assertEqual(rerun_arm_batch_view(request, self.log.pk).status_code, 403)

        request = self.factory.post(f"/x/{self.log.pk}/rerun/")
        request.user = self.superuser
        delegated = HttpResponse("ok")
        with patch(
            "ai.admin.request_logs._rerun_arm_batch", return_value=delegated,
        ) as rerun_mock:
            response = rerun_arm_batch_view(request, self.log.pk)
        self.assertIs(response, delegated)
        rerun_mock.assert_called_once()
        called_request, called_log = rerun_mock.call_args.args
        self.assertIs(called_request, request)
        self.assertEqual(called_log.pk, self.log.pk)


# ── ai/admin/dl_api_requests.py ────────────────────────────────────────────


class DLApiRequestsCoverageTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.staff = self.user_model.objects.create_user(
            username="cov_dl_staff", password="x", is_staff=True,
        )
        self.normal = self.user_model.objects.create_user(
            username="cov_dl_normal", password="x",
        )

    def _post(self, payload, user=None):
        from ai.admin.dl_api_requests import admin_dl_api_request_create_view

        request = self._admin_request(
            user or self.staff, method="post",
            path="/ai/admin/dl-api-requests/create/",
            data=payload if isinstance(payload, str) else json.dumps(payload),
            content_type="application/json",
        )
        return admin_dl_api_request_create_view(request)

    def test_row_none_created_and_resolved_value(self):
        from ai.admin.dl_api_requests import _row

        created_at = datetime(2026, 1, 2, 3, 4, tzinfo=dt_timezone.utc)
        obj = SimpleNamespace(
            pk=7, description="D", user_full_name="", username="u",
            external_user_id="", status="done", comment="c",
            created_at=None,
            resolved_at=datetime(2026, 1, 2, 5, 6, tzinfo=dt_timezone.utc),
            resolved_by_id=3,
            resolved_by=SimpleNamespace(get_full_name=lambda: "Админ", username="admin"),
        )
        row = _row(obj)
        self.assertEqual(row["created_label"], "—")
        self.assertEqual(row["resolved_label"], "02.01.2026 08:06")
        self.assertEqual(row["resolved_by"], "Админ")

    def test_view_forbidden_and_invalid_tab(self):
        from ai.admin.dl_api_requests import admin_dl_api_requests_view

        request = self._admin_request(self.normal, path="/ai/admin/dl-api-requests/")
        self.assertEqual(admin_dl_api_requests_view(request).status_code, 403)

        request = self._admin_request(
            self.staff, path="/ai/admin/dl-api-requests/", data={"tab": "bogus"},
        )
        response = admin_dl_api_requests_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context_data["tab"], "pending")

    def test_create_json_validation(self):
        response = self._post("{bad")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["message"], "Некорректный запрос")

        response = self._post(["not", "dict"])
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["message"], "Некорректный запрос")

    def test_create_uses_external_account_names(self):
        account_user = self.user_model.objects.create_user(
            username="cov_dl_acc", password="x", is_staff=True,
        )
        ExternalDLAccount.objects.create(
            user=account_user, external_user_id="DL-555", external_login="login",
            external_first_name="Иван", external_last_name="Петров",
        )
        response = self._post({"description": "Нужен API"}, user=account_user)
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        item = AIDLApiRequest.objects.get(pk=body["id"])
        self.assertEqual(item.external_user_id, "DL-555")
        self.assertEqual(item.user_full_name, "Иван Петров")

    def test_update_validation_and_pending_reset(self):
        from ai.admin.dl_api_requests import admin_dl_api_request_update_view

        def post(payload, user=None):
            request = self._admin_request(
                user or self.staff, method="post",
                path="/ai/admin/dl-api-requests/update/",
                data=payload if isinstance(payload, str) else json.dumps(payload),
                content_type="application/json",
            )
            return admin_dl_api_request_update_view(request)

        self.assertEqual(
            post({"id": 1, "status": "done"}, user=self.normal).status_code, 403,
        )
        self.assertEqual(post("{bad").status_code, 400)
        response = post({"id": "abc", "status": "done"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["message"], "Некорректный идентификатор",
        )
        self.assertEqual(post({"id": 999999, "status": "done"}).status_code, 404)

        item = AIDLApiRequest.objects.create(
            description="x", user=self.staff,
            status=AIDLApiRequest.STATUS_DONE,
            resolved_at=timezone.now(), resolved_by=self.staff,
        )
        response = post({"id": item.pk, "status": "bogus"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["message"], "Неизвестный статус")

        response = post({"id": item.pk, "status": "pending", "comment": "назад"})
        self.assertEqual(response.status_code, 200)
        item.refresh_from_db()
        self.assertEqual(item.status, AIDLApiRequest.STATUS_PENDING)
        self.assertEqual(item.comment, "назад")
        self.assertIsNone(item.resolved_at)
        self.assertIsNone(item.resolved_by_id)


# ── ai/admin/docs.py ───────────────────────────────────────────────────────


class DocsCoverageTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _request(self, user, path="/ai/admin/docs/"):
        return self._admin_request(user, path=path)

    def test_chapter_visibility_any_and_unknown_role(self):
        from ai.admin.docs import _chapter_visible_for_user

        request = SimpleNamespace(user=AnonymousUser())
        self.assertTrue(_chapter_visible_for_user(SimpleNamespace(min_role="any"), request))
        self.assertFalse(_chapter_visible_for_user(SimpleNamespace(min_role="mystery"), request))

    def test_index_no_visible_chapters_and_redirect(self):
        from ai.admin.docs import admin_docs_index_view

        limited = self.user_model.objects.create_user(
            username="cov_docs_limited", password="x",
        )
        group = self._view_as_group("cov-docs-admin-only", ["page.admin"])
        limited.ai_access_groups.add(group)
        request = self._request(limited)
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_docs_index_view(request)
        self.assertEqual(response.status_code, 403)

        staff = self.user_model.objects.create_user(
            username="cov_docs_staff", password="x", is_staff=True,
        )
        request = self._request(staff)
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_docs_index_view(request)
        self.assertEqual(response.status_code, 302)

    def test_docs_view_unknown_not_in_nav_and_unavailable(self):
        from ai.admin.docs import DocUnavailableError, admin_docs_view

        staff = self.user_model.objects.create_user(
            username="cov_docs_view", password="x", is_staff=True,
        )
        request = self._request(staff, path="/ai/admin/docs/user/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_docs_view(request, slug="user")
        self.assertEqual(response.status_code, 403)

        request = self._request(staff, path="/ai/admin/docs/developer/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"), patch(
            "ai.admin.docs.render_chapter_html",
            side_effect=DocUnavailableError("нет файла"),
        ):
            response = admin_docs_view(request, slug="developer")
        self.assertEqual(response.status_code, 200)
        self.assertIn("нет файла", response.content.decode("utf-8"))

    def test_download_unknown_and_unavailable(self):
        from ai.admin.docs import (
            DocUnavailableError,
            admin_docs_download_view,
        )

        staff = self.user_model.objects.create_user(
            username="cov_docs_dl", password="x", is_staff=True,
        )
        request = self._request(staff, path="/ai/admin/docs/nope/download/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            self.assertEqual(
                admin_docs_download_view(request, slug="nope").status_code, 403,
            )

        request = self._request(staff, path="/ai/admin/docs/developer/download/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"), patch(
            "ai.admin.docs.read_chapter_markdown",
            side_effect=DocUnavailableError("файл пропал"),
        ):
            response = admin_docs_download_view(request, slug="developer")
        self.assertEqual(response.status_code, 403)
        self.assertIn("файл пропал", response.content.decode("utf-8"))

    def test_content_unknown_and_unavailable(self):
        from ai.admin.docs import DocUnavailableError, admin_docs_content_view

        staff = self.user_model.objects.create_user(
            username="cov_docs_content", password="x", is_staff=True,
        )
        request = self._request(staff, path="/ai/admin/docs/nope/content/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_docs_content_view(request, slug="nope")
        self.assertEqual(response.status_code, 404)
        self.assertFalse(json.loads(response.content)["success"])

        request = self._request(staff, path="/ai/admin/docs/developer/content/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"), patch(
            "ai.admin.docs.render_chapter_html",
            side_effect=DocUnavailableError("нет файла"),
        ):
            response = admin_docs_content_view(request, slug="developer")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content)["error"], "нет файла")


# ── ai/admin/my_prompt.py ──────────────────────────────────────────────────


class MyPromptCoverageTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.superuser = self.user_model.objects.create_superuser(
            username="cov_mp_super", password="x", email="cov_mp@example.com",
        )
        self.normal = self.user_model.objects.create_user(
            username="cov_mp_normal", password="x",
        )

    def test_mine_only_request_attribute(self):
        self.assertTrue(is_mine_only_request(SimpleNamespace(_mine_only=True)))

    def test_view_forbidden_and_registry_missing(self):
        from ai.admin.my_prompt import admin_my_prompt_view

        request = self.factory.get("/ai/admin/prompts/my/")
        request.user = self.normal
        self.assertEqual(admin_my_prompt_view(request).status_code, 403)

        request = self.factory.get("/ai/admin/prompts/my/")
        request.user = self.superuser
        with patch.dict(ai_admin_site._registry, {}, clear=True):
            response = admin_my_prompt_view(request)
        self.assertEqual(response.status_code, 404)
        self.assertIn("Prompt admin is not registered", response.content.decode("utf-8"))

    def test_view_delegates_to_changelist(self):
        from ai.admin.my_prompt import admin_my_prompt_view

        request = self.factory.get("/ai/admin/prompts/my/")
        request.user = self.superuser
        fake_admin = SimpleNamespace(
            changelist_view=MagicMock(return_value=HttpResponse("ok")),
        )
        with patch.dict(ai_admin_site._registry, {Prompt: fake_admin}):
            response = admin_my_prompt_view(request)
        self.assertEqual(response.content, b"ok")
        self.assertTrue(request._mine_only)
        fake_admin.changelist_view.assert_called_once_with(
            request, extra_context={"mine_only": True},
        )


# ── ai/admin/export.py ─────────────────────────────────────────────────────


class ExportCoverageTests(SimpleTestCase):
    def test_failure_reason_detail_rows(self):
        from ai.admin.export import _failure_reason_detail_rows

        results = [
            {
                "task_node_id": 1001, "task_name": "T1",
                "model_key": "M1", "model_title": "Model One",
                "verdict": "failed", "failure_reason": "no_code",
                "failure_reason_label": "Не выкушен код",
            },
            {
                "task_node_id": None, "task_name": "",
                "model_key": "M2", "model_title": "Model Two",
                "verdict": "failed", "failure_reason": "compile_error",
            },
            {"verdict": "solved"},
        ]
        header, rows = _failure_reason_detail_rows(results, {"Model One": "MO"})
        self.assertEqual(header, ["Node ID", "Задача", "Модель", "Вердикт", "Причина"])
        self.assertEqual(rows, [
            [1001, "T1", "MO", "failed", "Не выкушен код"],
            ["", "", "Model Two", "failed", "compile_error"],
        ])

    def test_xlsx_with_failure_reasons(self):
        from openpyxl import load_workbook
        from ai.admin.export import build_arm_results_xlsx

        results = [
            {
                "task_node_id": 1001, "task_name": "Задача",
                "model_key": "M1", "model_title": "Model One",
                "verdict": "failed", "failure_reason": "no_code",
                "duration": 1.0,
            },
            {
                "task_node_id": 1001, "task_name": "Задача",
                "model_key": "M2", "model_title": "Model Two",
                "verdict": "solved", "duration": 2.0,
            },
        ]
        payload = build_arm_results_xlsx(results)
        wb = load_workbook(BytesIO(payload))
        summary_values = [
            cell.value
            for row in wb["Сводка"].iter_rows()
            for cell in row
            if cell.value is not None
        ]
        self.assertIn("Причина", summary_values)
        self.assertIn("Пар", summary_values)
        self.assertIn("Не выкушен код", summary_values)
        fail_rows = [
            [cell.value for cell in row]
            for row in wb["Сбои по парам"].iter_rows()
        ]
        self.assertIn([1001, "Задача", "MO", "failed", "no_code"], fail_rows)


# ── ai/admin/search.py ─────────────────────────────────────────────────────


class _NoSearchFieldsUserAdmin(UniversalUserSearchMixin, admin.ModelAdmin):
    search_fields = ()
    user_search_flat_fields = ("external_user_id", "username", "user_full_name")


class SearchCoverageTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.superuser = self.user_model.objects.create_superuser(
            username="cov_search_super", password="x", email="cov_s@example.com",
        )

    def test_universal_user_q_self_branch(self):
        mixin = SimpleNamespace(
            user_search_self=True,
            user_search_relations=(),
            user_search_flat_fields=(),
        )
        q = UniversalUserSearchMixin.get_universal_user_q(mixin, "Иван")
        self.assertIsNotNone(q)

    def test_universal_user_q_relation_none_skipped(self):
        mixin = SimpleNamespace(
            user_search_self=False,
            user_search_relations=("owner",),
            user_search_flat_fields=(),
        )
        with patch("ai.admin.search.user_identity_q", return_value=None):
            q = UniversalUserSearchMixin.get_universal_user_q(mixin, "Иван")
        self.assertIsNone(q)

    def test_get_search_results_without_search_fields(self):
        matching = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat", message="m",
            external_user_id="555999", status=AIRequestLog.STATUS_SUCCESS,
            sent_at=timezone.now(),
        )
        other = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat", message="m",
            external_user_id="666000", status=AIRequestLog.STATUS_SUCCESS,
            sent_at=timezone.now(),
        )
        request = self.factory.get("/x/", {"q": "555999"})
        request.user = self.superuser
        admin_obj = _NoSearchFieldsUserAdmin(AIRequestLog, ai_admin_site)
        results, may_have_duplicates = admin_obj.get_search_results(
            request, AIRequestLog.objects.all(), "555999",
        )
        self.assertTrue(may_have_duplicates)
        self.assertEqual(list(results.values_list("pk", flat=True)), [matching.pk])
        self.assertNotIn(other.pk, results.values_list("pk", flat=True))


# ── ai/admin/tokens.py ─────────────────────────────────────────────────────


class TokensCoverageTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def test_annotate_averages_batch_pairs(self):
        report = {
            "logs": {"total": {"requests": 0, "total_tokens": 0}},
            "batch": {"pairs": 2, "total": {"total_tokens": 101}},
        }
        _annotate_averages(report)
        self.assertEqual(report["batch"]["avg_per_pair"], 50)

    def test_view_forbidden_without_tokens_key(self):
        from ai.admin.tokens import admin_token_usage_view

        user = self.user_model.objects.create_user(
            username="cov_tokens_admin", password="x",
        )
        group = self._view_as_group("cov-tokens-page-admin", ["page.admin"])
        user.ai_access_groups.add(group)
        request = self._admin_request(user, path="/ai/admin/ai/tokens/")
        self.assertFalse(can_access_token_usage(request))
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_token_usage_view(request)
        self.assertEqual(response.status_code, 403)
