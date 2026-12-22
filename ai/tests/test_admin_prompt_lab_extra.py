"""Дополнительные тесты ai/admin/prompt_lab.py и prompt_lab_selection.py."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase
from django.utils import timezone

from ai.services.find_error_import import FindErrorImportError
from ai.services.find_error_selection import FindErrorSelectionError

from ai.models import (
    AIAccessGroup,
    AIAdminGroupPermission,
    AIRequestLog,
    FindErrorCase,
    FindErrorCaseGroup,
    ProgrammingLanguage,
    Prompt,
    PromptLabResult,
    PromptLabRun,
    Topic,
)

from .helpers import _AdminViewRequestMixin


class PromptLabExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.staff = get_user_model().objects.create_user(
            username="lab_extra_staff", password="x", is_staff=True,
        )
        self.outsider = get_user_model().objects.create_user(
            username="lab_extra_outsider", password="x",
        )

    def _call(self, user, view, method="get", path="/ai/admin/prompts/lab/",
              data=None, content_type=None):
        request = self._admin_request(
            user, method=method, path=path, data=data, content_type=content_type,
        )
        return view(request), request

    def _json_call(self, user, view, payload, path="/x/"):
        return self._call(
            user, view, method="post", path=path,
            data=json.dumps(payload), content_type="application/json",
        )[0]

    def _logs_only_user(self, username="lab_logs_only"):
        user = get_user_model().objects.create_user(username=username, password="x")
        perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.admin", defaults={"label": "Админка", "section": "page"},
        )
        group = AIAccessGroup.objects.create(name=f"group_{username}")
        group.permissions.add(perm)
        group.users.add(user)
        return user

    # --- страница и контекст ------------------------------------------------

    def test_page_builds_prompt_options_and_run_payloads(self):
        from ai.admin.prompt_lab import admin_prompt_lab_view

        language = ProgrammingLanguage.objects.create(language_name="PascalLab")
        topic = Topic.objects.create(topic_name_ru="Массивы", programming_language=language)
        Prompt.objects.create(
            mode="find_error", prompt_name_ru="Именованный",
            programming_language=language, topic=topic,
            prompt_text_ru="text",
        )
        Prompt.objects.create(
            mode="find_error", prompt_name_ru="",
            prompt_text_ru="text2",
        )
        Prompt.objects.create(
            mode="solve", prompt_name_ru="Не тот режим",
            prompt_text_ru="text3",
        )
        run_empty = PromptLabRun.objects.create(
            run_id="run-empty-name", status=PromptLabRun.STATUS_COMPLETED,
            run_name="", prompt_name="", case_count=0,
            started_at=timezone.now() - timezone.timedelta(hours=2),
            finished_at=timezone.now(),
            model_titles=["M1"], language_name="PascalLab", topic_name="Массивы",
        )
        run_named = PromptLabRun.objects.create(
            run_id="run-named", status=PromptLabRun.STATUS_RUNNING,
            run_name="Явное имя", prompt_name="Промпт",
            case_count=3, finished_at=None, language_name="", topic_name="",
        )

        response, _request = self._call(self.staff, admin_prompt_lab_view)
        self.assertEqual(response.status_code, 200)
        options = response.context_data["prompt_options"]
        self.assertEqual(options[0]["id"], "")
        labels = [opt["label"] for opt in options[1:]]
        self.assertTrue(any("Именованный — PascalLab — Массивы" in label for label in labels))
        self.assertTrue(any("#" in label for label in labels))
        self.assertFalse(any("Не тот режим" in label for label in labels))

        runs = {row["run_id"]: row for row in response.context_data["recent_runs"]}
        self.assertEqual(runs["run-empty-name"]["run_name"], "Поиск ошибок: по умолчанию")
        self.assertEqual(runs["run-empty-name"]["prompt_name"], "По умолчанию")
        self.assertEqual(runs["run-empty-name"]["status_display"], "Завершён")
        self.assertTrue(runs["run-empty-name"]["started_at"])
        self.assertTrue(runs["run-empty-name"]["finished_at"])
        self.assertEqual(runs["run-empty-name"]["language_name"], "PascalLab")
        self.assertEqual(runs["run-empty-name"]["topic_name"], "Массивы")
        self.assertEqual(runs["run-empty-name"]["model_titles"], ["M1"])
        self.assertEqual(runs["run-named"]["run_name"], "Явное имя")
        self.assertEqual(runs["run-named"]["finished_at"], "")
        self.assertIn("—", runs["run-named"]["language_name"])
        self.assertEqual(runs["run-named"]["topic_name"], "Без темы")

    # --- дерево курса -------------------------------------------------------

    def test_load_tree_denied_and_method(self):
        from ai.admin.prompt_lab import admin_prompt_lab_load_tree_view

        response = self._call(AnonymousUser(), admin_prompt_lab_load_tree_view)[0]
        self.assertEqual(response.status_code, 403)
        response = self._call(
            self.outsider, admin_prompt_lab_load_tree_view,
            method="post", data="{}", content_type="application/json",
        )[0]
        self.assertEqual(response.status_code, 403)
        response = self._call(
            self.staff, admin_prompt_lab_load_tree_view, method="get",
        )[0]
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "POST")

    def test_load_tree_invalid_input_and_dl_errors(self):
        from ai.admin.prompt_lab import admin_prompt_lab_load_tree_view
        from ai.services.dl_course_tree import DlCourseTreeError

        # Битый JSON → пустой payload → course_id=0 → штатная ошибка загрузки.
        response = self._call(
            self.staff, admin_prompt_lab_load_tree_view, method="post",
            data="not-json", content_type="application/json",
        )[0]
        self.assertEqual(response.status_code, 400)
        self.assertFalse(json.loads(response.content)["ok"])
        self.assertIn("Укажите курс DL", json.loads(response.content)["message"])

        response = self._json_call(
            self.staff, admin_prompt_lab_load_tree_view, {"course_id": "abc"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertIn("Некорректный id курса", json.loads(response.content)["message"])

        with patch(
            "ai.admin.prompt_lab.load_course_tree",
            side_effect=DlCourseTreeError("сломалось", status_code=502, hint="!"),
        ):
            response = self._json_call(
                self.staff, admin_prompt_lab_load_tree_view, {"course_id": 5},
            )
        self.assertEqual(response.status_code, 502)
        self.assertEqual(json.loads(response.content)["message"], "сломалось!")

    def test_load_tree_session_id_resolution_and_form_fallback(self):
        from ai.admin.prompt_lab import admin_prompt_lab_load_tree_view

        # Явный session_id в JSON важнее сессии.
        with patch(
            "ai.admin.prompt_lab.load_course_tree",
            return_value={"tree": [], "task_count": 0, "stale": False},
        ) as load:
            request = self._admin_request(
                self.staff, method="post", path="/x/",
                data=json.dumps({"course_id": 10, "session_id": "  PAYLOAD "}),
                content_type="application/json",
            )
            request.session["external_session_id"] = "SESSION"
            response = admin_prompt_lab_load_tree_view(request)
        self.assertEqual(response.status_code, 200)
        load.assert_called_once_with(session_id="PAYLOAD", course_id=10)

        # Пустой/битый JSON → fallback на request.POST и сессию.
        with patch(
            "ai.admin.prompt_lab.load_course_tree",
            return_value={"tree": [], "task_count": 0, "stale": False},
        ) as load:
            request = self._admin_request(
                self.staff, method="post", path="/x/",
                data={"course_id": "20"}, content_type=None,
            )
            request.session["external_session_id"] = " SESSION "
            # RequestFactory form body не JSON, _json_body вернёт {}.
            response = admin_prompt_lab_load_tree_view(request)
        self.assertEqual(response.status_code, 200)
        load.assert_called_once_with(session_id="SESSION", course_id=20)

        # Нет ни payload, ни сессии → resolve_dl_session_id.
        with patch(
            "ai.admin.prompt_lab.load_course_tree",
            return_value={"tree": [], "task_count": 0, "stale": False},
        ) as load, patch(
            "ai.core.http_utils.resolve_dl_session_id", return_value="PROTO",
        ):
            response = self._json_call(
                self.staff, admin_prompt_lab_load_tree_view, {"course_id": 30},
            )
        self.assertEqual(response.status_code, 200)
        load.assert_called_once_with(session_id="PROTO", course_id=30)

    # --- запуск -------------------------------------------------------------

    def test_start_denied_method_defaults_and_error(self):
        from ai.admin.prompt_lab import admin_prompt_lab_start_view
        from ai.runners.prompt_lab_runner import PromptLabError

        response = self._call(
            AnonymousUser(), admin_prompt_lab_start_view, method="post",
            data="{}", content_type="application/json",
        )[0]
        self.assertEqual(response.status_code, 403)
        response = self._call(self.staff, admin_prompt_lab_start_view, method="get")[0]
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "POST")

        with patch("ai.admin.prompt_lab.start_prompt_lab_run") as start:
            start.return_value = SimpleNamespace(run_id="run-defaults")
            response = self._call(
                self.staff, admin_prompt_lab_start_view, method="post",
                path="/x/", data="not-json", content_type="application/json",
            )[0]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["run_id"], "run-defaults")
        kwargs = start.call_args.kwargs
        self.assertEqual(kwargs["case_ids"], [])
        self.assertEqual(kwargs["model_keys"], [])
        self.assertIsNone(kwargs["prompt_id"])
        self.assertEqual(kwargs["run_name"], "")
        self.assertEqual(kwargs["fixer_mode"], "same_model")
        self.assertEqual(kwargs["fixer_model_key"], "")
        self.assertEqual(kwargs["max_repair_attempts"], 1)
        self.assertEqual(kwargs["reference_mode"], "auto")
        self.assertEqual(kwargs["session_id"], "")
        self.assertEqual(kwargs["run_params"], {
            "source": "prompt_lab_page", "has_dl_session": False,
        })

        with patch("ai.admin.prompt_lab.start_prompt_lab_run") as start:
            start.return_value = SimpleNamespace(run_id="run-explicit")
            response = self._json_call(self.staff, admin_prompt_lab_start_view, {
                "case_ids": [1, 2], "model_keys": ["M"],
                "prompt_id": 4, "run_name": "Имя",
                "fixer_mode": "fixed_model", "fixer_model_key": "F",
                "max_repair_attempts": 3, "reference_mode": "require",
                "session_id": "SID-1",
            })
        self.assertEqual(response.status_code, 200)
        kwargs = start.call_args.kwargs
        self.assertEqual(kwargs["case_ids"], [1, 2])
        self.assertEqual(kwargs["model_keys"], ["M"])
        self.assertEqual(kwargs["prompt_id"], 4)
        self.assertEqual(kwargs["fixer_mode"], "fixed_model")
        self.assertEqual(kwargs["fixer_model_key"], "F")
        self.assertEqual(kwargs["max_repair_attempts"], 3)
        self.assertEqual(kwargs["reference_mode"], "require")
        self.assertEqual(kwargs["session_id"], "SID-1")
        self.assertEqual(kwargs["run_params"]["has_dl_session"], True)

        with patch(
            "ai.admin.prompt_lab.start_prompt_lab_run",
            side_effect=PromptLabError("Не выбрано ни одного кейса."),
        ):
            response = self._json_call(self.staff, admin_prompt_lab_start_view, {})
        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content)
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"], "Не выбрано ни одного кейса.")

    # --- статус -------------------------------------------------------------

    def test_status_denied_method_missing_and_not_found(self):
        from ai.admin.prompt_lab import admin_prompt_lab_status_view

        response = self._call(
            AnonymousUser(), admin_prompt_lab_status_view, path="/x/?run_id=1",
        )[0]
        self.assertEqual(response.status_code, 403)
        response = self._call(
            self.staff, admin_prompt_lab_status_view, method="post",
        )[0]
        self.assertEqual(response.status_code, 405)
        self.assertEqual(response["Allow"], "GET")
        response = self._call(
            self.staff, admin_prompt_lab_status_view, path="/x/",
        )[0]
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["error"], "Не указан run_id.")
        with patch(
            "ai.admin.prompt_lab.get_prompt_lab_snapshot", return_value=None,
        ) as snapshot:
            response = self._call(
                self.staff, admin_prompt_lab_status_view, path="/x/?run_id=missing",
            )[0]
        snapshot.assert_called_once_with("missing", light=True)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content)["error"], "Прогон не найден.")

    # --- тело результата ----------------------------------------------------

    def _make_result(self, run_id="run-body"):
        run = PromptLabRun.objects.create(
            run_id=run_id, status=PromptLabRun.STATUS_COMPLETED,
            case_count=1, case_ids=[], model_keys=["M"],
        )
        group = FindErrorCaseGroup.objects.create(
            dataset="body_ds", name="Группа тела", source_ref=f"body_ds/{run_id}",
        )
        case = FindErrorCase.objects.create(
            group=group, name="Кейс", source_ref=f"body_ds/{run_id}/case",
            code="int main() { return 1; }",
        )
        result = PromptLabResult.objects.create(
            run=run, case=case, case_ref=case.source_ref, case_name="Кейс",
            group_name="Группа тела", model_key="M", model_title="Модель",
            status=PromptLabResult.STATUS_OK, parsed_codes=[3],
            expected_codes=[3], matched_codes=[3], exact_match=True,
            precision=1.0, recall=1.0, f1=1.0,
        )
        return run, case, result

    def test_result_body_methods_not_found_and_denied(self):
        from ai.admin.prompt_lab import admin_prompt_lab_result_body_view

        run, _case, result = self._make_result()

        def call_body(user, result_id, method="get"):
            request = self._admin_request(
                user, method=method, path=f"/x/{result_id}/",
            )
            return admin_prompt_lab_result_body_view(request, result_id)

        response = call_body(self.outsider, result.pk, method="post")
        self.assertEqual(response.status_code, 405)

        # outsider без прав: GET → 403.
        response = call_body(self.outsider, result.pk)
        self.assertEqual(response.status_code, 403)

        # staff (page.prompt_lab) — неизвестный id → 404.
        response = call_body(self.staff, 999999)
        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            json.loads(response.content)["error"], "Результат не найден.",
        )
        # Без привязанного кейса — original_code пустой.
        result2 = PromptLabResult.objects.create(
            run=run, case=None, case_ref="no-case", model_key="M2",
            status=PromptLabResult.STATUS_OK,
        )
        request = self._admin_request(
            self.staff, path=f"/x/{result2.pk}/",
        )
        response = admin_prompt_lab_result_body_view(request, result2.pk)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content)["result"]["original_code"], "")

    def test_result_body_logs_only_scope(self):
        from ai.admin.prompt_lab import admin_prompt_lab_result_body_view

        run, _case, result = self._make_result("run-logs-only")
        logs_user = self._logs_only_user("lab_logs_owner")
        other_logs_user = self._logs_only_user("lab_logs_other")

        def call_body(user, result_id):
            request = self._admin_request(user, path=f"/x/{result_id}/")
            return admin_prompt_lab_result_body_view(request, result_id)

        # Результата нет для logs-only пользователя (ранняя ветка) → 404.
        response = call_body(logs_user, 999999)
        self.assertEqual(response.status_code, 404)

        # Записи журнала ещё нет → 403.
        response = call_body(logs_user, result.pk)
        self.assertEqual(response.status_code, 403)

        # Чужой лог → 403 (строгий скоуп «только свои»).
        log = AIRequestLog.objects.create(
            user=logs_user, sent_at=timezone.now(), lab_run_id=run.run_id,
            mode=AIRequestLog.MODE_FIND_ERROR_BATCH,
        )
        response = call_body(other_logs_user, result.pk)
        self.assertEqual(response.status_code, 403)

        # Свой лог → 200 и полный набор полей результата.
        response = call_body(logs_user, result.pk)
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)["result"]
        self.assertEqual(body["id"], result.pk)
        self.assertEqual(body["run_id"], run.run_id)
        self.assertEqual(body["original_code"], "int main() { return 1; }")
        self.assertEqual(body["parsed_codes"], [3])
        self.assertEqual(body["dl_status_display"], "Не запускался")
        log.delete()

    # --- отмена/пауза/продолжение ------------------------------------------

    def test_cancel_pause_resume_views(self):
        from ai.admin.prompt_lab import (
            admin_prompt_lab_cancel_view,
            admin_prompt_lab_pause_view,
            admin_prompt_lab_resume_view,
        )
        from ai.runners.prompt_lab_runner import (
            cancel_prompt_lab_run,
            pause_prompt_lab_run,
            resume_prompt_lab_run,
        )

        cases = [
            (admin_prompt_lab_cancel_view, "ai.admin.prompt_lab.cancel_prompt_lab_run",
             cancel_prompt_lab_run, "Прогон не найден или уже завершён."),
            (admin_prompt_lab_pause_view, "ai.admin.prompt_lab.pause_prompt_lab_run",
             pause_prompt_lab_run, "Прогон не найден или уже не выполняется."),
            (admin_prompt_lab_resume_view, "ai.admin.prompt_lab.resume_prompt_lab_run",
             resume_prompt_lab_run, "Прогон не найден или не стоит на паузе."),
        ]
        for view, target, _real, not_found_message in cases:
            with self.subTest(view=view.__name__):
                response = self._call(
                    AnonymousUser(), view, method="post", path="/x/",
                    data="{}", content_type="application/json",
                )[0]
                self.assertEqual(response.status_code, 403)
                response = self._call(self.staff, view, method="get")[0]
                self.assertEqual(response.status_code, 405)
                response = self._call(
                    self.staff, view, method="post", path="/x/",
                    data="not-json", content_type="application/json",
                )[0]
                self.assertEqual(response.status_code, 400)
                self.assertEqual(
                    json.loads(response.content)["error"], "Не указан run_id.",
                )
                with patch(target, return_value=False):
                    response = self._json_call(self.staff, view, {"run_id": "run-1"})
                self.assertEqual(response.status_code, 404)
                self.assertEqual(
                    json.loads(response.content)["error"], not_found_message,
                )
                with patch(target, return_value=True) as action:
                    response = self._json_call(self.staff, view, {"run_id": "run-1"})
                self.assertEqual(response.status_code, 200)
                self.assertTrue(json.loads(response.content)["ok"])
                if view is admin_prompt_lab_cancel_view:
                    self.assertEqual(action.call_args.kwargs["user"].pk, self.staff.pk)

    # --- экспорт CSV --------------------------------------------------------

    def test_export_denied_method_not_found_and_none_metrics(self):
        from ai.admin.prompt_lab import admin_prompt_lab_export_view

        response = self._call(
            AnonymousUser(), admin_prompt_lab_export_view, path="/x/?run_id=1",
        )[0]
        self.assertEqual(response.status_code, 403)
        response = self._call(
            self.staff, admin_prompt_lab_export_view, method="post",
        )[0]
        self.assertEqual(response.status_code, 405)
        response = self._call(
            self.staff, admin_prompt_lab_export_view, path="/x/",
        )[0]
        self.assertEqual(response.status_code, 404)
        self.assertEqual(json.loads(response.content)["error"], "Прогон не найден.")

        run = PromptLabRun.objects.create(
            run_id="run-csv-empty", status=PromptLabRun.STATUS_COMPLETED,
            case_count=1, case_ids=[], model_keys=["M"],
        )
        case = None
        group = FindErrorCaseGroup.objects.create(
            dataset="csv_ds", name="Группа CSV", source_ref="csv_ds/group",
        )
        case = FindErrorCase.objects.create(
            group=group, name="Кейс CSV", source_ref="csv_ds/group/case",
            code="x", status=FindErrorCase.STATUS_DRAFT,
            labels_status="unknown", baseline_status="passed",
        )
        PromptLabResult.objects.create(
            run=run, case=case, case_ref=case.source_ref, case_name="",
            group_name="Группа CSV", model_key="model_key_fallback",
            model_title="", status=PromptLabResult.STATUS_OK,
            precision=None, recall=None, f1=None,
            expected_codes=[3, 17], parsed_codes=[3, 7],
            matched_codes=[3], missed_codes=[17], extra_codes=[7],
            exact_match=False, fixer_model_key="fixer_fallback",
            fixer_model_title="", reference_used=True,
            reference_source="manual", duration_seconds=1.239,
            baseline_status="passed",
            tokens=10, tokens_prompt=20,
        )
        response = self._call(
            self.staff, admin_prompt_lab_export_view,
            path="/x/?run_id=run-csv-empty",
        )[0]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/csv; charset=utf-8")
        self.assertIn('filename="prompt-lab-run-csv-empty.csv"', response["Content-Disposition"])
        text = response.content.decode("utf-8-sig")
        lines = text.strip().splitlines()
        self.assertEqual(len(lines), 2)
        self.assertIn("model_key_fallback", lines[1])
        self.assertIn("fixer_fallback", lines[1])
        self.assertIn("нет", lines[1])
        self.assertIn("1.24", lines[1])
        self.assertIn("known", lines[1])
        self.assertIn("Прошла DL", lines[1])


class PromptLabSelectionExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.staff = get_user_model().objects.create_user(
            username="sel_staff", password="x", is_staff=True,
        )
        self.outsider = get_user_model().objects.create_user(
            username="sel_outsider", password="x",
        )
        self.language = ProgrammingLanguage.objects.create(language_name="PascalSel")
        self.group = FindErrorCaseGroup.objects.create(
            dataset="sel_ds", name="Задача выбора", source_ref="sel_ds/task1",
            programming_language=self.language, dl_node_id=1, dl_course_id=2,
        )

    def _call(self, user, view, method="post", path="/x/", data=None,
              content_type=None):
        request = self._admin_request(
            user, method=method, path=path, data=data, content_type=content_type,
        )
        return view(request), request

    def _json_call(self, user, view, payload=None, path="/x/", raw=None):
        body = raw if raw is not None else json.dumps(payload or {})
        return self._call(
            user, view, method="post", path=path,
            data=body, content_type="application/json",
        )[0]

    def _all_views(self):
        from ai.admin import prompt_lab_selection as mod

        return [
            mod.admin_lab_tasks_dl_view,
            mod.admin_lab_tasks_archive_inspect_view,
            mod.admin_lab_tasks_archive_import_view,
            mod.admin_lab_tasks_db_view,
            mod.admin_lab_programs_dl_fetch_view,
            mod.admin_lab_programs_dl_import_view,
            mod.admin_lab_programs_archive_inspect_view,
            mod.admin_lab_programs_archive_import_view,
            mod.admin_lab_programs_db_view,
        ]

    # --- общие проверки -----------------------------------------------------

    def test_helpers_list_and_json_body(self):
        from ai.admin.prompt_lab_selection import _json_body, _list, _session_id

        self.assertEqual(_list(" a, b ,, "), ["a", "b"])
        self.assertEqual(_list(["x", " y "]), ["x", " y "])
        self.assertEqual(_list(None), [])
        self.assertEqual(_list(""), [])
        self.assertEqual(_list(42), [42])
        non_dict = self._admin_request(
            self.staff, method="post", data="[]",
            content_type="application/json",
        )
        self.assertEqual(_json_body(non_dict), {})
        request = self._admin_request(
            self.staff, method="post", data="not-json",
            content_type="application/json",
        )
        request.session["external_session_id"] = " SESS "
        self.assertEqual(_json_body(request), {})
        self.assertEqual(_session_id(request, {}), "SESS")
        self.assertEqual(_session_id(request, {"session_id": " PAY "}), "PAY")
        with patch(
            "ai.core.http_utils.resolve_dl_session_id", return_value="PROTO",
        ):
            request.session["external_session_id"] = ""
            self.assertEqual(_session_id(request, {}), "PROTO")

    def test_all_views_deny_outsider_and_reject_non_post(self):
        for view in self._all_views():
            with self.subTest(view=view.__name__):
                response = self._call(
                    self.outsider, view, method="post",
                    data="{}", content_type="application/json",
                )[0]
                self.assertEqual(response.status_code, 403)
                self.assertIn(b"Access denied", response.content)

                response = self._call(
                    AnonymousUser(), view, method="post",
                    data="{}", content_type="application/json",
                )[0]
                self.assertEqual(response.status_code, 403)

                response = self._call(self.staff, view, method="get")[0]
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response["Allow"], "POST")

    # --- задачи из DL -------------------------------------------------------

    def test_tasks_dl_success_args_fallbacks_and_errors(self):
        from ai.admin.prompt_lab_selection import admin_lab_tasks_dl_view

        with patch(
            "ai.admin.prompt_lab_selection.import_selected_dl_tasks",
            return_value={"groups": [{"id": 1}], "errors": []},
        ) as service:
            response = self._json_call(self.staff, admin_lab_tasks_dl_view, {
                "session_id": " SID ", "course_id": "1450",
                "node_ids": " 7, 8 ,", "language_id": self.language.pk,
            })
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["ok"])
        self.assertEqual(data["groups"], [{"id": 1}])
        service.assert_called_once_with(
            user=self.staff, session_id="SID", course_id=1450,
            node_ids=["7", "8"], language_id=self.language.pk,
        )

        # Битый JSON + сессия в request.session.
        with patch(
            "ai.admin.prompt_lab_selection.import_selected_dl_tasks",
            return_value={"groups": [], "errors": []},
        ) as service:
            request = self._admin_request(
                self.staff, method="post", path="/x/",
                data="broken", content_type="application/json",
            )
            request.session["external_session_id"] = " SESS "
            response = admin_lab_tasks_dl_view(request)
        self.assertEqual(response.status_code, 200)
        service.assert_called_once_with(
            user=self.staff, session_id="SESS", course_id=0,
            node_ids=[], language_id=None,
        )

        # Нет сессии → resolve_dl_session_id.
        with patch(
            "ai.admin.prompt_lab_selection.import_selected_dl_tasks",
            return_value={"groups": [], "errors": []},
        ) as service, patch(
            "ai.core.http_utils.resolve_dl_session_id", return_value="PROTO",
        ):
            response = self._json_call(self.staff, admin_lab_tasks_dl_view, {})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(service.call_args.kwargs["session_id"], "PROTO")

        for exc in (
            FindErrorSelectionError("нет сессии"),
            FindErrorImportError("ошибка импорта"),
        ):
            with self.subTest(exc=type(exc).__name__), patch(
                "ai.admin.prompt_lab_selection.import_selected_dl_tasks",
                side_effect=exc,
            ):
                response = self._json_call(
                    self.staff, admin_lab_tasks_dl_view, {},
                )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(json.loads(response.content), {
                "ok": False, "error": str(exc),
            })

        response = self._json_call(
            self.staff, admin_lab_tasks_dl_view, {"course_id": "abc"},
        )
        self.assertEqual(response.status_code, 400)
        self.assertFalse(json.loads(response.content)["ok"])

    # --- задачи из архива ---------------------------------------------------

    def test_tasks_archive_inspect_and_import(self):
        from ai.admin.prompt_lab_selection import (
            admin_lab_tasks_archive_import_view,
            admin_lab_tasks_archive_inspect_view,
        )

        upload = SimpleUploadedFile(
            "tasks.zip", b"zip-bytes", content_type="application/zip",
        )
        with patch(
            "ai.admin.prompt_lab_selection.inspect_archive",
            return_value={"token": "tok", "counts": {"tasks": 1}},
        ) as inspect:
            response = self._call(
                self.staff, admin_lab_tasks_archive_inspect_view,
                data={"archive": upload, "dataset_key": "  my_ds  "},
            )[0]
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["ok"])
        kwargs = inspect.call_args.kwargs
        self.assertEqual(kwargs["uploaded_file"].name, "tasks.zip")
        self.assertEqual(kwargs["uploaded_file"].size, len(b"zip-bytes"))
        self.assertEqual(kwargs["user"], self.staff)
        self.assertEqual(kwargs["mode"], "tasks")
        self.assertEqual(kwargs["dataset_key"], "my_ds")

        # Реальная ошибка сервиса без файла.
        response = self._call(
            self.staff, admin_lab_tasks_archive_inspect_view, data={},
        )[0]
        self.assertEqual(response.status_code, 400)
        self.assertIn("Файл архива не передан", json.loads(response.content)["error"])

        with patch(
            "ai.admin.prompt_lab_selection.inspect_archive",
            side_effect=FindErrorImportError("плохой архив"),
        ):
            response = self._call(
                self.staff, admin_lab_tasks_archive_inspect_view,
                data={"archive": SimpleUploadedFile("bad.zip", b"x")},
            )[0]
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["error"], "плохой архив")

        with patch(
            "ai.admin.prompt_lab_selection.import_selected_archive_tasks",
            return_value={"groups": [{"id": 2}]},
        ) as service:
            response = self._json_call(self.staff, admin_lab_tasks_archive_import_view, {
                "token": 123, "paths": "a.txt, b.txt",
                "language_id": self.language.pk,
            })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["ok"])
        service.assert_called_once_with(
            token="123", user=self.staff, paths=["a.txt", "b.txt"],
            language_id=self.language.pk,
        )

        with patch(
            "ai.admin.prompt_lab_selection.import_selected_archive_tasks",
            side_effect=FindErrorSelectionError("задача не найдена"),
        ):
            response = self._json_call(
                self.staff, admin_lab_tasks_archive_import_view, {},
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["error"], "задача не найдена")

        with patch(
            "ai.admin.prompt_lab_selection.import_selected_archive_tasks",
            return_value={"groups": []},
        ) as service:
            response = self._json_call(
                self.staff, admin_lab_tasks_archive_import_view, raw="bad",
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(service.call_args.kwargs, {
            "token": "", "user": self.staff, "paths": [], "language_id": None,
        })

    # --- задачи из БД -------------------------------------------------------

    def test_tasks_db_filters_and_errors(self):
        from ai.admin.prompt_lab_selection import admin_lab_tasks_db_view

        with patch(
            "ai.admin.prompt_lab_selection.search_tasks",
            return_value={"groups": [], "total": 0, "truncated": False},
        ) as service:
            response = self._json_call(self.staff, admin_lab_tasks_db_view, {
                "language_id": self.language.pk, "dataset": "  sel_ds  ",
                "query": "  задача ", "has_statement": True,
                "has_reference": 1,
            })
        self.assertEqual(response.status_code, 200)
        service.assert_called_once_with(
            language_id=self.language.pk, dataset="sel_ds", query="задача",
            has_statement=True, has_reference=True,
        )

        with patch(
            "ai.admin.prompt_lab_selection.search_tasks",
            return_value={"groups": [], "total": 0, "truncated": False},
        ) as service:
            response = self._json_call(
                self.staff, admin_lab_tasks_db_view, raw="not-json",
            )
        self.assertEqual(response.status_code, 200)
        service.assert_called_once_with(
            language_id=None, dataset="", query="",
            has_statement=False, has_reference=False,
        )

        for exc in (FindErrorSelectionError("bad"), ValueError("value bad")):
            with self.subTest(exc=type(exc).__name__), patch(
                "ai.admin.prompt_lab_selection.search_tasks", side_effect=exc,
            ):
                response = self._json_call(
                    self.staff, admin_lab_tasks_db_view, {},
                )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(json.loads(response.content)["error"], str(exc))

    # --- программы из DL ----------------------------------------------------

    def test_programs_dl_fetch_and_import(self):
        from ai.admin.prompt_lab_selection import (
            admin_lab_programs_dl_fetch_view,
            admin_lab_programs_dl_import_view,
        )

        with patch(
            "ai.admin.prompt_lab_selection.fetch_dl_programs",
            return_value={"programs": [], "errors": []},
        ) as service:
            response = self._json_call(self.staff, admin_lab_programs_dl_fetch_view, {
                "session_id": " SID ", "group_ids": "1, 2",
                "extension": " .mpc ", "limit_per_task": "5",
            })
        self.assertEqual(response.status_code, 200)
        service.assert_called_once_with(
            session_id="SID", group_ids=["1", "2"],
            extension=".mpc", limit_per_task=5,
        )

        with patch(
            "ai.admin.prompt_lab_selection.fetch_dl_programs",
            return_value={"programs": [], "errors": []},
        ) as service:
            response = self._json_call(
                self.staff, admin_lab_programs_dl_fetch_view,
                {"limit_per_task": "-7"},
            )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(service.call_args.kwargs["limit_per_task"], 0)

        # Битый JSON + сессия в request.session (покрывает _session_id второго модуля).
        with patch(
            "ai.admin.prompt_lab_selection.fetch_dl_programs",
            return_value={"programs": [], "errors": []},
        ) as service:
            request = self._admin_request(
                self.staff, method="post", path="/x/",
                data="not-json", content_type="application/json",
            )
            request.session["external_session_id"] = " SESS "
            response = admin_lab_programs_dl_fetch_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(service.call_args.kwargs["session_id"], "SESS")

        response = self._json_call(
            self.staff, admin_lab_programs_dl_fetch_view,
            {"limit_per_task": "abc"},
        )
        self.assertEqual(response.status_code, 400)

        with patch(
            "ai.admin.prompt_lab_selection.fetch_dl_programs",
            side_effect=FindErrorSelectionError("нет сессии"),
        ):
            response = self._json_call(
                self.staff, admin_lab_programs_dl_fetch_view, {},
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["error"], "нет сессии")

        with patch(
            "ai.admin.prompt_lab_selection.import_selected_dl_programs",
            return_value={"cases": [{"id": 5}]},
        ) as service:
            response = self._json_call(self.staff, admin_lab_programs_dl_import_view, {
                "session_id": "SID", "programs": [{"code": "x"}],
                "language_id": self.language.pk,
            })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["ok"])
        service.assert_called_once_with(
            user=self.staff, session_id="SID",
            selected=[{"code": "x"}], language_id=self.language.pk,
        )

        with patch(
            "ai.admin.prompt_lab_selection.import_selected_dl_programs",
            side_effect=FindErrorImportError("нельзя"),
        ):
            response = self._json_call(
                self.staff, admin_lab_programs_dl_import_view, {},
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["error"], "нельзя")

    # --- программы из архива ------------------------------------------------

    def test_programs_archive_inspect_and_import(self):
        from ai.admin.prompt_lab_selection import (
            admin_lab_programs_archive_import_view,
            admin_lab_programs_archive_inspect_view,
        )

        upload = SimpleUploadedFile(
            "programs.zip", b"zip-bytes", content_type="application/zip",
        )
        with patch(
            "ai.admin.prompt_lab_selection.inspect_archive",
            return_value={"token": "tok", "counts": {"files": 1}},
        ) as inspect:
            response = self._call(
                self.staff, admin_lab_programs_archive_inspect_view,
                data={
                    "archive": upload,
                    "extension": " .pas ",
                    "dataset_key": " ds ",
                    "group_ids": json.dumps([self.group.pk]),
                },
            )[0]
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["ok"])
        kwargs = inspect.call_args.kwargs
        self.assertEqual(kwargs["mode"], "programs")
        self.assertEqual(kwargs["extension"], ".pas")
        self.assertEqual(kwargs["dataset_key"], "ds")
        self.assertEqual([g.pk for g in kwargs["groups"]], [self.group.pk])
        self.assertIsNotNone(kwargs["groups"][0].programming_language)

        # Битый JSON group_ids → пустой список групп.
        with patch(
            "ai.admin.prompt_lab_selection.inspect_archive",
            return_value={"token": "tok", "counts": {"files": 0}},
        ) as inspect:
            response = self._call(
                self.staff, admin_lab_programs_archive_inspect_view,
                data={
                    "archive": SimpleUploadedFile("p.zip", b"zip"),
                    "group_ids": "not-json",
                },
            )[0]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(inspect.call_args.kwargs["groups"], [])

        with patch(
            "ai.admin.prompt_lab_selection.inspect_archive",
            side_effect=FindErrorSelectionError("выберите язык"),
        ):
            response = self._call(
                self.staff, admin_lab_programs_archive_inspect_view,
                data={"archive": SimpleUploadedFile("p.zip", b"zip")},
            )[0]
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["error"], "выберите язык")

        with patch(
            "ai.admin.prompt_lab_selection.import_selected_archive_programs",
            return_value={"cases": [{"id": 9}]},
        ) as service:
            selection = [{"path": "a.pas", "group_id": self.group.pk}]
            response = self._json_call(
                self.staff, admin_lab_programs_archive_import_view,
                {
                    "token": 77, "selections": selection,
                    "language_id": self.language.pk,
                },
            )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["ok"])
        service.assert_called_once_with(
            token="77", user=self.staff, selections=selection,
            language_id=self.language.pk,
        )

        with patch(
            "ai.admin.prompt_lab_selection.import_selected_archive_programs",
            side_effect=FindErrorSelectionError("файл не найден"),
        ):
            response = self._json_call(
                self.staff, admin_lab_programs_archive_import_view, {},
            )
        self.assertEqual(response.status_code, 400)
        self.assertEqual(json.loads(response.content)["error"], "файл не найден")

    # --- программы из БД ----------------------------------------------------

    def test_programs_db_filters_and_errors(self):
        from ai.admin.prompt_lab_selection import admin_lab_programs_db_view

        with patch(
            "ai.admin.prompt_lab_selection.search_programs",
            return_value={"cases": [], "total": 0, "truncated": False},
        ) as service:
            response = self._json_call(self.staff, admin_lab_programs_db_view, {
                "group_ids": " 1, 2 ", "language_id": self.language.pk,
                "status": " ready ", "labels_status": " known ",
                "baseline_status": " passed ", "code": 7, "query": " bad ",
            })
        self.assertEqual(response.status_code, 200)
        service.assert_called_once_with(
            group_ids=["1", "2"], language_id=self.language.pk,
            status="ready", labels_status="known", baseline_status="passed",
            code=7, query="bad",
        )

        with patch(
            "ai.admin.prompt_lab_selection.search_programs",
            return_value={"cases": [], "total": 0, "truncated": False},
        ) as service:
            response = self._json_call(
                self.staff, admin_lab_programs_db_view, raw="bad-json",
            )
        self.assertEqual(response.status_code, 200)
        service.assert_called_once_with(
            group_ids=[], language_id=None, status="", labels_status="",
            baseline_status="", code=None, query="",
        )

        for exc in (FindErrorSelectionError("bad"), ValueError("value bad")):
            with self.subTest(exc=type(exc).__name__), patch(
                "ai.admin.prompt_lab_selection.search_programs", side_effect=exc,
            ):
                response = self._json_call(
                    self.staff, admin_lab_programs_db_view, {},
                )
            self.assertEqual(response.status_code, 400)
            self.assertEqual(json.loads(response.content)["error"], str(exc))
