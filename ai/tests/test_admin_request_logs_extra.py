"""Additional branch-coverage tests for ai/admin/request_logs.py."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponseForbidden
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.utils import timezone

from ai.models import (
    AIModelTestResult,
    AIModelTestRun,
    AIPinnedBatchRun,
    AIRequestLog,
    ExternalDLAccount,
    ProgrammingLanguage,
    PromptLabResult,
    PromptLabRun,
    Task,
    Topic,
)

from .helpers import _AdminViewRequestMixin, make_prompt_developer


class RequestLogHelperTests(SimpleTestCase):
    def test_batch_run_id_prefers_stored_and_falls_back_to_message(self):
        from ai.admin.request_logs import _batch_run_id_from_log

        stored = SimpleNamespace(batch_run_id="  " + "a" * 32, message="")
        self.assertEqual(_batch_run_id_from_log(stored), "a" * 32)

        legacy = SimpleNamespace(
            batch_run_id="", message="Batch solve rerun " + "b" * 32,
        )
        self.assertEqual(_batch_run_id_from_log(legacy), "b" * 32)

        self.assertIsNone(_batch_run_id_from_log(
            SimpleNamespace(batch_run_id="", message="plain"),
        ))

    def test_lab_id_and_predicate(self):
        from ai.admin.request_logs import _is_lab_run_log, _lab_run_id_from_log

        self.assertEqual(
            _lab_run_id_from_log(SimpleNamespace(lab_run_id="c" * 32)), "c" * 32,
        )
        self.assertIsNone(_lab_run_id_from_log(SimpleNamespace(lab_run_id="  ")))
        log = SimpleNamespace(
            source="arm", mode="find_error_batch", lab_run_id="c" * 32,
        )
        self.assertTrue(_is_lab_run_log(log))
        log.mode = "batch_solve"
        self.assertFalse(_is_lab_run_log(log))

    def test_status_helpers_unknown_values(self):
        from ai.admin.request_logs import (
            batch_run_status_class,
            batch_run_status_display,
            lab_run_status_class,
            lab_run_status_display,
        )

        self.assertEqual(batch_run_status_display("unknown"), "")
        self.assertEqual(lab_run_status_display("unknown"), "")
        self.assertEqual(lab_run_status_class("success"), "ai-recent-logs-ok")
        self.assertEqual(batch_run_status_class("paused"), "ai-recent-logs-neutral")
        self.assertEqual(batch_run_status_class("failed"), "ai-recent-logs-err")

    def test_run_name_and_finish_meta_fallbacks(self):
        from ai.admin.request_logs import run_finish_meta, run_name_for

        self.assertEqual(run_name_for(None), "—")
        self.assertEqual(
            run_name_for(SimpleNamespace(run_name="", run_params={"run_name": "old"})),
            "old",
        )
        self.assertEqual(
            run_name_for(SimpleNamespace(run_name="", run_params=None)), "—",
        )

        finished = timezone.now()
        self.assertEqual(
            run_finish_meta(SimpleNamespace(finished_at=finished, started_at=None)),
            {"run_finished_at": run_finish_meta(
                SimpleNamespace(finished_at=finished, started_at=finished)
            )["run_finished_at"], "run_duration_display": ""},
        )
        self.assertEqual(
            run_finish_meta(SimpleNamespace(finished_at=None, started_at=finished)),
            {"run_finished_at": "", "run_duration_display": ""},
        )

    def test_parse_date_and_apply_date_range_ignore_garbage(self):
        from ai.admin.request_logs import _apply_date_range, _parse_date

        self.assertEqual(_parse_date("  "), "")
        self.assertEqual(_parse_date("not-a-date"), "")
        self.assertEqual(_parse_date("2026-01-02"), "2026-01-02")

        class FakeQS:
            def __init__(self):
                self.filters = []

            def filter(self, **kw):
                self.filters.append(kw)
                return self

        qs = FakeQS()
        _apply_date_range(qs, "garbage", "also-garbage")
        self.assertEqual(qs.filters, [])
        _apply_date_range(qs, "2026-01-02", "2026-01-03")
        self.assertEqual(len(qs.filters), 2)

    def test_log_admin_display_methods(self):
        from ai.admin.request_logs import AIRequestLogAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import AIRequestLog as LogModel

        model_admin = AIRequestLogAdmin(LogModel, ai_admin_site)
        obj = SimpleNamespace(
            user_full_name="", username="", external_user_id="",
            model_names=None, duration_seconds=None,
            task_node_id=None, task_name="", prompt_name="",
            programming_language_name="", topic_name="",
            get_mode_display=lambda: "",
        )
        self.assertEqual(model_admin.sender_display(obj), "—")
        obj.external_user_id = "42"
        self.assertIn("[42]", model_admin.sender_display(obj))
        obj.user_full_name = "Иван"
        self.assertTrue(model_admin.sender_display(obj).startswith("Иван "))
        self.assertEqual(model_admin.model_names_display(obj), "—")
        self.assertEqual(model_admin.duration_seconds_display(obj), "—")
        obj.duration_seconds = 1.6
        self.assertEqual(model_admin.duration_seconds_display(obj), "2")
        self.assertEqual(model_admin.task_display(obj), "—")
        obj.task_node_id = 777
        obj.task_name = ""
        displayed = model_admin.task_display(obj)
        self.assertIn("777", displayed)
        self.assertIn("cid=1450", displayed)
        self.assertEqual(model_admin.prompt_name(obj), "—")
        self.assertEqual(model_admin.programming_language_name(obj), "—")
        self.assertEqual(model_admin.topic_name_display(obj), "—")
        self.assertEqual(model_admin.mode_display(obj), "—")

    def test_tasks_preview(self):
        from ai.admin.request_logs import _tasks_preview

        self.assertEqual(_tasks_preview([]), "—")
        one = [{"name": "A", "node_id": 1}]
        self.assertEqual(_tasks_preview(one), "A (1)")
        many = [{"name": chr(65 + i), "node_id": i} for i in range(5)]
        self.assertTrue(_tasks_preview(many).endswith("+2 ещё"))
        self.assertEqual(
            _tasks_preview(many, limit=5),
            ", ".join(f"{t['name']} ({t['node_id']})" for t in many),
        )

    def test_pin_author_name(self):
        from ai.admin.request_logs import _pin_author_name

        self.assertEqual(
            _pin_author_name(
                SimpleNamespace(get_full_name=lambda: "  ", username="fallback")
            ),
            "fallback",
        )
        self.assertEqual(
            _pin_author_name(SimpleNamespace(username="nick")), "nick",
        )
        self.assertEqual(
            _pin_author_name(
                SimpleNamespace(get_full_name=lambda: " Фамилия Имя ", username="x")
            ),
            "Фамилия Имя",
        )


class RequestLogScopedAccessTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="rl_scope_admin", password="x", email="rl@t.com",
        )
        self.developer = get_user_model().objects.create_user(
            username="rl_scope_dev", password="x",
        )
        make_prompt_developer(self.developer)
        self.foreign_log = AIRequestLog.objects.create(
            user=self.superuser, username="rl_scope_admin", source="chat",
            mode="chat", message="foreign",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )

    def _request(self, user):
        request = self.factory.get("/x/")
        request.user = user
        request.session = {}
        return request

    def test_missing_log_returns_404_json_and_403_html(self):
        from ai.admin.request_logs import _get_scoped_log

        log, error = _get_scoped_log(self._request(self.superuser), 999999)
        self.assertIsNone(log)
        self.assertEqual(error.status_code, 404)
        log, error = _get_scoped_log(
            self._request(self.superuser), 999999, json_errors=False,
        )
        self.assertIsNone(log)
        self.assertIsInstance(error, HttpResponseForbidden)
        self.assertEqual(error.status_code, 403)

    def test_foreign_unpinned_denied_and_pinned_allowed_read_only(self):
        from ai.admin.request_logs import _get_scoped_log

        log, error = _get_scoped_log(
            self._request(self.developer), self.foreign_log.pk,
        )
        self.assertIsNone(log)
        self.assertEqual(error.status_code, 403)

        AIPinnedBatchRun.objects.create(
            user=self.superuser, log=self.foreign_log,
        )
        log, error = _get_scoped_log(
            self._request(self.developer), self.foreign_log.pk,
        )
        self.assertIsNone(error)
        self.assertEqual(log.pk, self.foreign_log.pk)

        log, error = _get_scoped_log(
            self._request(self.developer), self.foreign_log.pk,
            allow_pinned=False,
        )
        self.assertIsNone(log)
        self.assertEqual(error.status_code, 403)

        log, error = _get_scoped_log(
            self._request(self.developer), self.foreign_log.pk,
            json_errors=False, allow_pinned=False,
        )
        self.assertIsNone(log)
        self.assertEqual(error.status_code, 403)

    def test_build_log_table_row_and_recent_rows_no_access(self):
        from ai.admin.request_logs import build_log_table_row, build_recent_log_rows

        row = build_log_table_row(self.foreign_log)
        self.assertFalse(row["is_batch"])
        self.assertEqual(row["duration_display"], "—")
        self.assertEqual(row["sender_display"], "rl_scope_admin")

        data = build_recent_log_rows(self._request(AnonymousUser()), limit=3)
        self.assertFalse(data["can_view_logs"])
        self.assertEqual(data["recent_logs"], [])

    def test_build_journal_rows_empty_and_lab_without_ids(self):
        from ai.admin.request_logs import build_journal_rows, build_lab_rows_for_logs

        request = self._request(self.superuser)
        self.assertEqual(build_journal_rows(request, []), [])
        lab_log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="find_error_batch",
            message="lab", lab_run_id="", status=AIRequestLog.STATUS_SUCCESS,
            sent_at=timezone.now(),
        )
        self.assertEqual(build_lab_rows_for_logs(request, [lab_log]), [])


class RequestLogBuildersTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="rl_build_admin", password="x", email="rl_b@t.com",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang,
        )
        self.task = Task.objects.create(
            node_id=8101, name="Задача", statement="x",
            topic=self.topic, programming_language=self.lang,
            file_extension=".pas",
        )
        self.run_id = "1" * 32
        self.run = AIModelTestRun.objects.create(
            run_id=self.run_id, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_RUNNING, course_id=1450,
            run_name="Мой прогон", started_at=timezone.now() - timedelta(seconds=30),
        )
        AIModelTestResult.objects.create(
            run=self.run, task=self.task, model_key="M1", model_title="Model One",
            status="ok", verdict="solved", file_extension_snapshot=".pas",
            topic_name_snapshot="Массивы", prompt_id=11, prompt_name="Промпт",
        )
        AIModelTestResult.objects.create(
            run=self.run, task=self.task, model_key="M2", model_title="Model Two",
            status="ok", verdict="failed", file_extension_snapshot="",
        )
        self.log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message=f"Batch solve run {self.run_id}",
            batch_run_id=self.run_id, status=AIRequestLog.STATUS_SUCCESS,
            sent_at=timezone.now(),
        )

    def _request(self, user=None):
        request = self.factory.get("/x/")
        request.user = user or self.superuser
        request.session = {}
        return request

    def test_build_batch_rows_with_pinned_ids_and_missing_run(self):
        from ai.admin.request_logs import build_batch_rows_for_logs

        AIPinnedBatchRun.objects.create(user=self.superuser, log=self.log)
        rows = build_batch_rows_for_logs(
            self._request(), [self.log], pinned_log_ids={self.log.pk},
        )
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row["pinned"])
        self.assertEqual(row["run_name"], "Мой прогон")
        self.assertEqual(row["topics"], ["Массивы"])
        self.assertEqual(row["prompts"], [{"id": 11, "name": "Промпт"}])
        self.assertEqual(row["models"], ["Model One", "Model Two"])
        self.assertEqual((row["total_pairs"], row["solved"], row["failed"]), (2, 1, 1))
        self.assertEqual(row["file_extension"], ".pas")
        self.assertEqual(row["programming_language_name"], "Pascal")

        missing_log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message="Batch solve run " + "2" * 32, batch_run_id="2" * 32,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        rows = build_batch_rows_for_logs(self._request(), [missing_log])
        self.assertEqual(rows[0]["run_name"], "—")
        self.assertEqual(rows[0]["topics_display"], "—")
        self.assertEqual(rows[0]["file_extension"], "")

    def test_build_journal_rows_skips_deleted_batch_run(self):
        from ai.admin.request_logs import build_journal_rows

        deleted = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message="Batch solve run " + "3" * 32, batch_run_id="3" * 32,
            status=AIRequestLog.STATUS_ERROR, sent_at=timezone.now(),
        )
        # batch_contexts says "this is a batch log", but the run was deleted
        # from DB, so build_batch_rows_for_logs yields no row -> log skipped.
        with patch(
            "ai.admin.request_logs.build_batch_rows_for_logs", return_value=[],
        ):
            rows = build_journal_rows(
                self._request(), [deleted],
                batch_contexts={deleted.pk: {"run_id": "3" * 32}},
            )
        self.assertEqual(rows, [])

    def test_build_journal_rows_batch_and_plain_together(self):
        from ai.admin.request_logs import build_journal_rows

        plain = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat", message="hi",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        rows = build_journal_rows(self._request(), [self.log, plain])
        self.assertEqual(len(rows), 2)
        self.assertTrue(rows[0]["is_batch"])
        self.assertEqual(rows[0]["row"]["tasks_total"], 1)
        self.assertEqual(rows[0]["row"]["tasks_solved_count"], 1)
        self.assertEqual(rows[0]["row"]["tasks_unsolved_count"], 0)
        self.assertFalse(rows[1]["is_batch"])

    def test_build_lab_rows_and_pin_author(self):
        from ai.admin.request_logs import build_lab_rows_for_logs

        run_id = "4" * 32
        lab_run = PromptLabRun.objects.create(
            run_id=run_id, run_name="", status=PromptLabRun.STATUS_COMPLETED,
            prompt_id_snapshot=55, prompt_name="Лаб промпт",
            language_name="Pascal", topic_name="Массивы",
            model_titles=["Lab Model"], case_count=3,
            started_at=timezone.now() - timedelta(seconds=5),
            finished_at=timezone.now(),
        )
        PromptLabResult.objects.create(
            run=lab_run, model_key="M", status="ok", exact_match=True,
            metrics_status="scored",
        )
        PromptLabResult.objects.create(
            run=lab_run, model_key="M", status="error", metrics_status="invalid",
        )
        lab_log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="find_error_batch",
            message="lab", lab_run_id=run_id,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        AIPinnedBatchRun.objects.create(user=self.superuser, log=lab_log)

        rows = build_lab_rows_for_logs(self._request(), [lab_log])
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertTrue(row["is_lab"])
        self.assertTrue(row["pinned"])
        self.assertEqual(row["run_name"], "Поиск ошибок: Лаб промпт")
        self.assertEqual(row["cases_total"], 3)
        self.assertEqual(row["cases_done"], 2)
        self.assertEqual(row["cases_exact"], 1)
        self.assertEqual(row["cases_errors"], 1)
        self.assertEqual(row["cases_invalid"], 1)
        self.assertEqual(row["prompts"], [{"id": 55, "name": "Лаб промпт"}])
        self.assertEqual(row["model_display"], "Lab Model")

        lab_log2 = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="find_error_batch",
            message="missing", lab_run_id="5" * 32,
            status=AIRequestLog.STATUS_ERROR, sent_at=timezone.now(),
        )
        missing_rows = build_lab_rows_for_logs(self._request(), [lab_log2])
        self.assertEqual(missing_rows[0]["prompt_display"], "по умолчанию")
        self.assertEqual(missing_rows[0]["programming_language_name"], "—")

    def test_lab_snapshot_and_counters_views(self):
        from ai.admin.request_logs import (
            admin_lab_counters_view,
            admin_lab_snapshot_view,
        )

        run_id = "6" * 32
        lab_run = PromptLabRun.objects.create(
            run_id=run_id, status=PromptLabRun.STATUS_RUNNING, case_count=4,
        )
        PromptLabResult.objects.create(
            run=lab_run, model_key="M", status="ok", exact_match=True,
        )
        lab_log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="find_error_batch",
            message="lab", lab_run_id=run_id,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
            received_at=timezone.now(),
        )
        plain_log = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat", message="x",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )

        request = self._admin_request(
            self.superuser, path=f"/ai/admin/ai/request_logs/{lab_log.pk}/lab-snapshot/",
        )
        self.assertEqual(
            admin_lab_snapshot_view(request, plain_log.pk).status_code, 404,
        )
        with patch(
            "ai.runners.prompt_lab_runner.get_prompt_lab_snapshot", return_value=None,
        ):
            self.assertEqual(
                admin_lab_snapshot_view(request, lab_log.pk).status_code, 404,
            )
        with patch(
            "ai.runners.prompt_lab_runner.get_prompt_lab_snapshot",
            return_value={"run_id": run_id},
        ), patch(
            "ai.services.find_error_catalog.get_error_catalog",
            return_value={"E1": "Ошибка"},
        ):
            response = admin_lab_snapshot_view(request, lab_log.pk)
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertTrue(body["ok"])
        self.assertEqual(body["error_catalog"], {"E1": "Ошибка"})

        # Counters: method / empty / invisible / success.
        post = self._admin_request(
            self.superuser, method="post", path="/ai/admin/ai/request_logs/lab-counters/",
        )
        self.assertEqual(admin_lab_counters_view(post).status_code, 405)
        empty = self._admin_request(
            self.superuser, path="/ai/admin/ai/request_logs/lab-counters/",
            data={"run_ids": "bad"},
        )
        self.assertEqual(json.loads(admin_lab_counters_view(empty).content)["runs"], {})
        no_visible = self._admin_request(
            self.superuser, path="/ai/admin/ai/request_logs/lab-counters/",
            data={"run_ids": "7" * 32},
        )
        self.assertEqual(
            json.loads(admin_lab_counters_view(no_visible).content)["runs"], {},
        )
        ok = self._admin_request(
            self.superuser, path="/ai/admin/ai/request_logs/lab-counters/",
            data={"run_ids": run_id.upper()},
        )
        body = json.loads(admin_lab_counters_view(ok).content)
        self.assertEqual(body["runs"][run_id]["cases_total"], 4)
        self.assertEqual(body["runs"][run_id]["exact"], 1)
        self.assertEqual(body["runs"][run_id]["status_display"], "Выполняется…")

    def test_counters_cache_hit_and_erased_run(self):
        from ai.admin.request_logs import admin_request_logs_counters_view

        request = self._admin_request(
            self.superuser, path="/ai/admin/ai/request_logs/counters/",
            data={"run_ids": self.run_id},
        )
        with patch(
            "ai.services.cache_epochs.perf_cache_ttl", return_value=5,
        ), patch(
            "ai.services.cache_epochs.cache_key", return_value="counter-key",
        ), patch(
            "django.core.cache.cache.get",
            return_value={"ok": True, "runs": {"cached": {}}},
        ):
            body = json.loads(admin_request_logs_counters_view(request).content)
        self.assertEqual(body, {"ok": True, "runs": {"cached": {}}})

        # Erased run: log still visible, run row removed -> fallback status/log.
        self.run.delete()
        request2 = self._admin_request(
            self.superuser, path="/ai/admin/ai/request_logs/counters/",
            data={"run_ids": self.run_id},
        )
        with patch(
            "ai.services.cache_epochs.perf_cache_ttl", return_value=0,
        ):
            body = json.loads(admin_request_logs_counters_view(request2).content)
        info = body["runs"][self.run_id]
        self.assertEqual(info["status"], "")
        self.assertEqual(info["status_display"], self.log.get_status_display())

    def test_xlsx_running_note_and_empty_results(self):
        from ai.admin.request_logs import admin_request_log_xlsx_view

        request = self._admin_request(
            self.superuser,
            path=f"/ai/admin/ai/request_logs/{self.log.pk}/xlsx/",
        )
        response = admin_request_log_xlsx_view(request, self.log.pk)
        self.assertEqual(response.status_code, 200)
        self.assertIn("spreadsheetml", response["Content-Type"])

        self.run.results.all().delete()
        request2 = self._admin_request(
            self.superuser,
            path=f"/ai/admin/ai/request_logs/{self.log.pk}/xlsx/",
        )
        response = admin_request_log_xlsx_view(request2, self.log.pk)
        self.assertEqual(response.status_code, 404)

    def test_detail_json_method_access_and_missing_run(self):
        from ai.admin.request_logs import admin_request_log_detail_json_view

        post = self._admin_request(
            self.superuser, method="post",
            path=f"/ai/admin/ai/request_logs/{self.log.pk}/detail-json/",
        )
        self.assertEqual(
            admin_request_log_detail_json_view(post, self.log.pk).status_code, 405,
        )
        anon = self._admin_request(
            AnonymousUser(), path="/x/",
        )
        self.assertEqual(
            admin_request_log_detail_json_view(anon, self.log.pk).status_code, 403,
        )
        self.run.delete()
        request = self._admin_request(
            self.superuser,
            path=f"/ai/admin/ai/request_logs/{self.log.pk}/detail-json/",
        )
        body = json.loads(
            admin_request_log_detail_json_view(request, self.log.pk).content
        )
        self.assertTrue(body["log"]["is_batch"])
        self.assertEqual(body["log"]["run_name"], "")
        self.assertEqual(body["log"]["response_text"], "")

    def test_batch_snapshot_and_view_branches(self):
        from ai.admin.request_logs import admin_batch_snapshot_view

        request = self._admin_request(
            self.superuser,
            path=f"/ai/admin/ai/request_logs/{self.log.pk}/batch-snapshot/",
        )
        body = json.loads(admin_batch_snapshot_view(request, self.log.pk).content)
        self.assertEqual(body["run_id"], self.run_id)
        self.assertTrue(body["report"]["interim"])
        self.assertEqual(body["run_completed_pairs"], 2)

        self.run.delete()
        request2 = self._admin_request(
            self.superuser,
            path=f"/ai/admin/ai/request_logs/{self.log.pk}/batch-snapshot/",
        )
        self.assertEqual(
            admin_batch_snapshot_view(request2, self.log.pk).status_code, 404,
        )

    def test_recent_batch_rows_legacy_fallback(self):
        from ai.admin.request_logs import build_recent_batch_rows

        legacy = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="solve",
            message="Batch solve run " + "8" * 32, batch_run_id="",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        request = self._admin_request(
            self.superuser, path="/ai/admin/ai/aiappsettings/1/change/",
        )
        data = build_recent_batch_rows(request, limit=5)
        ids = [r["id"] for r in data["recent_batch_runs"]]
        self.assertIn(legacy.pk, ids)
        self.assertIn(self.log.pk, ids)

        request_anon = self._admin_request(AnonymousUser(), path="/x/")
        data = build_recent_batch_rows(request_anon, limit=5)
        self.assertEqual(data["recent_batch_runs"], [])


class RequestLogViewsExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="rl_views_admin", password="x", email="rl_v@t.com",
        )
        self.normal = get_user_model().objects.create_user(
            username="rl_views_user", password="x",
        )
        self.log = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat",
            message="hello", model_names=["ModelKey"],
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )

    def test_daily_report_filters_and_backfill_exception(self):
        from ai.admin.request_logs import admin_daily_report_view
        from ai.models import DLEducationName

        account = ExternalDLAccount.objects.create(
            user=self.normal, external_user_id="9001", external_login="student9001",
            education_school_id="10", education_school_no="5",
            education_group_mask_id="77",
            education_school_name="School X", education_group_name="Group Y",
        )
        AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat",
            message="student", external_user_id="9001",
            username="student9001", user_full_name="Иванов Иван",
            status=AIRequestLog.STATUS_ERROR, sent_at=timezone.now(),
        )
        AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat",
            message="local", username="localnick", user_full_name="",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        DLEducationName.objects.create(
            kind=DLEducationName.KIND_SCHOOL, key="10", title="Школа из справочника",
        )
        from ai.core.constants import MOSCOW_TZ
        today_msk = timezone.localtime(timezone.now(), MOSCOW_TZ).date().isoformat()
        request = self._admin_request(
            self.superuser, path="/ai/admin/ai/request_logs/daily/",
            data={
                "date_from": today_msk,
                "date_to": today_msk,
                "student": "Иванов", "group": "Group Y", "school": "School X",
            },
        )
        with patch(
            "ai.admin.request_logs.schedule_education_backfill",
            side_effect=RuntimeError("queue down"),
        ):
            response = admin_daily_report_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.context_data["rows"]), 1)
        row = response.context_data["rows"][0]
        self.assertEqual(row["display_name"], "Иванов Иван")
        self.assertEqual(row["group_title"], "Group Y")
        self.assertEqual(row["school_title"], "School X")
        self.assertEqual(row["count"], 1)
        self.assertIn(today_msk.split("-")[-1] + "." + today_msk.split("-")[1] + "." + today_msk.split("-")[0], response.context_data["date_label"])

        # Local-only display and unfiltered local key fallback.
        request2 = self._admin_request(
            self.superuser, path="/ai/admin/ai/request_logs/daily/",
            data={"student": "localnick"},
        )
        with patch("ai.admin.request_logs.schedule_education_backfill"):
            response2 = admin_daily_report_view(request2)
        self.assertEqual(response2.context_data["rows"][0]["display_name"], "localnick")

    def test_logs_view_org_filter_invalid_mode_and_pagination_cleanup(self):
        from ai.admin.request_logs import admin_request_logs_view

        account_user = get_user_model().objects.create_user(
            username="org_account_user", password="x",
        )
        ExternalDLAccount.objects.create(
            user=account_user, external_user_id="9001",
            education_group_name="Group Y",
        )
        AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat",
            message="org", external_user_id="9001",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        request = self._admin_request(
            self.superuser, path="/ai/admin/ai/request_logs/",
            data={
                "mode": "not-a-mode", "org": "Group Y, School X",
                "date_from": "['']", "page": "not-a-number",
            },
        )
        response = admin_request_logs_view(request)
        self.assertEqual(response.status_code, 200)
        rows = response.context_data["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["row"]["external_user_id"], "9001")
        self.assertNotIn("date_from", response.context_data["filters_query"])

    def test_model_filter_q_runtime_title(self):
        from ai.admin.request_logs import _model_filter_q

        with patch(
            "ai.admin.request_logs.get_runtime_model_handlers",
            return_value={"key": {"title": "Nice Title"}},
        ):
            q = _model_filter_q("key")
        self.assertEqual(len(q.children), 2)
        self.assertEqual(q.children[1], ("model_names__contains", ["Nice Title"]))

        with patch(
            "ai.admin.request_logs.get_runtime_model_handlers",
            return_value={"same": {"title": "same"}},
        ):
            q = _model_filter_q("same")
        self.assertEqual(len(q.children), 1)

    def test_resend_request_flow_branches(self):
        from ai.admin.request_logs import resend_request_view

        request = self._admin_request(
            self.normal, method="post",
            path=f"/ai/admin/ai/request_logs/{self.log.pk}/resend/",
        )
        self.assertEqual(resend_request_view(request, self.log.pk).status_code, 403)

        handler_info = {
            "ModelKey": {"title": "Model Title", "handler": object()},
        }
        request = self._admin_request(
            self.superuser, method="post",
            path=f"/ai/admin/ai/request_logs/{self.log.pk}/resend/",
        )
        with patch(
            "ai.admin.request_logs.get_runtime_model_handlers",
            return_value=handler_info,
        ), patch(
            "asgiref.sync.async_to_sync",
            return_value=lambda msg, cid: ("ответ", 11, False, False, 7),
        ):
            response = resend_request_view(request, self.log.pk)
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertTrue(body["success"])
        created = AIRequestLog.objects.get(pk=body["new_log_id"])
        self.assertEqual(created.response_text, "ответ")
        self.assertEqual(created.tokens, 11)
        self.assertEqual(created.tokens_prompt, 7)

        # Empty response -> success:false, 200.
        request = self._admin_request(
            self.superuser, method="post",
            path=f"/ai/admin/ai/request_logs/{self.log.pk}/resend/",
        )
        with patch(
            "ai.admin.request_logs.get_runtime_model_handlers",
            return_value=handler_info,
        ), patch(
            "asgiref.sync.async_to_sync",
            return_value=lambda msg, cid: "",
        ):
            response = resend_request_view(request, self.log.pk)
        body = json.loads(response.content)
        self.assertFalse(body["success"])
        self.assertIn("пустой ответ", body["error"])

        # Exception -> 500 JSON.
        request = self._admin_request(
            self.superuser, method="post",
            path=f"/ai/admin/ai/request_logs/{self.log.pk}/resend/",
        )
        with patch(
            "ai.admin.request_logs.get_runtime_model_handlers",
            return_value=handler_info,
        ), patch(
            "asgiref.sync.async_to_sync",
            return_value=lambda msg, cid: (_ for _ in ()).throw(RuntimeError("boom")),
        ):
            response = resend_request_view(request, self.log.pk)
        self.assertEqual(response.status_code, 500)
        self.assertEqual(json.loads(response.content)["error"], "boom")

    def test_resend_non_batch_validation_errors(self):
        from ai.admin.request_logs import resend_request_view

        no_model = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat",
            message="hi", model_names=[],
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        request = self._admin_request(
            self.superuser, method="post",
            path=f"/ai/admin/ai/request_logs/{no_model.pk}/resend/",
        )
        self.assertEqual(
            json.loads(resend_request_view(request, no_model.pk).content)["error"],
            "В логе не указана модель",
        )

        unknown = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat",
            message="hi", model_names=["Nope"],
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        request = self._admin_request(
            self.superuser, method="post",
            path=f"/ai/admin/ai/request_logs/{unknown.pk}/resend/",
        )
        with patch(
            "ai.admin.request_logs.get_runtime_model_handlers",
            return_value={"Other": {"title": "Other", "handler": object()}},
        ):
            response = resend_request_view(request, unknown.pk)
        self.assertEqual(response.status_code, 400)
        self.assertIn("недоступна", json.loads(response.content)["error"])

        empty = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat",
            message="   ", model_names=["Other"],
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        request = self._admin_request(
            self.superuser, method="post",
            path=f"/ai/admin/ai/request_logs/{empty.pk}/resend/",
        )
        with patch(
            "ai.admin.request_logs.get_runtime_model_handlers",
            return_value={"Other": {"title": "Other", "handler": object()}},
        ):
            response = resend_request_view(request, empty.pk)
        self.assertEqual(
            json.loads(response.content)["error"], "В логе пустое сообщение",
        )

    def test_resend_batch_rerun_branches(self):
        from ai.admin.request_logs import resend_request_view

        batch_log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message="Batch solve run " + "a" * 32,
            batch_run_id="a" * 32, status=AIRequestLog.STATUS_SUCCESS,
            sent_at=timezone.now(),
        )
        request = self._admin_request(
            self.superuser, method="post",
            path=f"/ai/admin/ai/request_logs/{batch_log.pk}/resend/",
        )
        self.assertEqual(resend_request_view(request, batch_log.pk).status_code, 404)

        run_id = "a" * 32
        run = AIModelTestRun.objects.create(
            run_id=run_id, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED, course_id=1450,
        )
        request = self._admin_request(
            self.superuser, method="post",
            path=f"/ai/admin/ai/request_logs/{batch_log.pk}/resend/",
        )
        self.assertEqual(resend_request_view(request, batch_log.pk).status_code, 400)

        task = Task.objects.create(node_id=8201, name="T")
        result = AIModelTestResult.objects.create(
            run=run, task=task, model_key="M1", status="ok",
            file_extension_snapshot=".pas",
        )
        with patch(
            "ai.admin.request_logs._resolve_dl_session_id", return_value="",
        ):
            response = resend_request_view(request, batch_log.pk)
        self.assertEqual(response.status_code, 400)
        self.assertIn("DLSID", json.loads(response.content)["error"])

        with patch(
            "ai.admin.request_logs._resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.runners.arm_runner.start_batch_solve_run",
            return_value=("b" * 32, None),
        ) as start_mock, patch(
            "ai.runners.arm_runner.get_arm_run_snapshot",
            return_value={"run_id": "b" * 32},
        ):
            response = resend_request_view(request, batch_log.pk)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["success"])
        self.assertEqual(start_mock.call_args.kwargs["solve_file_extension"], ".pas")

        # Missing extension branch.
        result.file_extension_snapshot = ""
        result.save(update_fields=["file_extension_snapshot"])
        with patch(
            "ai.admin.request_logs._resolve_dl_session_id", return_value="DLSID",
        ):
            response = resend_request_view(request, batch_log.pk)
        self.assertEqual(response.status_code, 400)
        self.assertIn("расширение", json.loads(response.content)["error"])

    def test_task_text_view_branches(self):
        from ai.admin.request_logs import admin_request_log_task_text_view

        Task.objects.create(
            node_id=8301, name="Cached", statement="<p>Текст</p>",
        )
        request = self._admin_request(
            self.superuser, path="/x/", data={"node_id": "8301"},
        )
        body = json.loads(admin_request_log_task_text_view(request).content)
        self.assertEqual(body["source"], "cache")
        self.assertEqual(body["statement"], "<p>Текст</p>")

        bad = self._admin_request(
            self.superuser, path="/x/", data={"node_id": "abc"},
        )
        self.assertEqual(admin_request_log_task_text_view(bad).status_code, 400)

        no_session = self._admin_request(
            self.superuser, path="/x/", data={"node_id": "8302"},
        )
        with patch(
            "ai.admin.request_logs._resolve_dl_session_id", return_value="",
        ):
            response = admin_request_log_task_text_view(no_session)
        self.assertEqual(response.status_code, 503)

        from ai.admin.request_logs import DLServerError
        dl_err = self._admin_request(
            self.superuser, path="/x/", data={"node_id": "8302"},
        )
        with patch(
            "ai.admin.request_logs._resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.admin.request_logs.fetch_task_info", side_effect=DLServerError("bad"),
        ):
            response = admin_request_log_task_text_view(dl_err)
        self.assertEqual(response.status_code, 502)

        # Empty statement -> raw re-fetch + strip_tags.
        raw_req = self._admin_request(
            self.superuser, path="/x/", data={"node_id": "8303"},
        )
        with patch(
            "ai.admin.request_logs._resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.admin.request_logs.fetch_task_info",
            side_effect=[
                {"statement": "", "name": ""},
                {"statement": "<b>Условие</b>"},
            ],
        ):
            response = admin_request_log_task_text_view(raw_req)
        body = json.loads(response.content)
        self.assertEqual(body["statement"], "Условие")
        self.assertEqual(body["name"], "8303")

        # Empty after fallback -> 404.
        empty_req = self._admin_request(
            self.superuser, path="/x/", data={"node_id": "8304"},
        )
        with patch(
            "ai.admin.request_logs._resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.admin.request_logs.fetch_task_info",
            return_value={"statement": "", "name": "N"},
        ):
            response = admin_request_log_task_text_view(empty_req)
        self.assertEqual(response.status_code, 404)

        access = self._admin_request(
            self.normal, path="/x/", data={"node_id": "8301"},
        )
        self.assertEqual(admin_request_log_task_text_view(access).status_code, 403)

    def test_resolve_dl_session_id_session_and_cookie(self):
        from ai.admin.request_logs import _resolve_dl_session_id

        request = self._admin_request(self.superuser, path="/x/")
        request.session["external_session_id"] = "  SESSIONID  "
        self.assertEqual(_resolve_dl_session_id(request), "SESSIONID")

        request.session["external_session_id"] = ""
        with patch(
            "ai.admin.request_logs.resolve_dl_session_id", return_value="COOKIEID",
        ):
            self.assertEqual(_resolve_dl_session_id(request), "COOKIEID")
