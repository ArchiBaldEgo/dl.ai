"""Дополнительное покрытие: строковые представления/delete моделей и
error-ветки админ-вьюх. Не меняет прод-код и существующие тесты."""

import codecs
import json
from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.db import IntegrityError
from django.test import RequestFactory, TestCase
from django.utils import timezone

from ai.models import (
    AIAccessGroup,
    AIAdminGroupPermission,
    AICourseTreeCache,
    AIDevTask,
    AIDevTaskDeveloperGrant,
    AIDLApiRequest,
    AIAppSettings,
    AIModelAvailability,
    AIModelHealthRun,
    AIModelStats,
    AIModelTestResult,
    AIModelTestRun,
    AIPinnedBatchRun,
    AIRequestLog,
    AIUserModel,
    AIWizardSeen,
    ArmPromptBinding,
    AuthorAlias,
    AuthorNickCanonical,
    DevTaskDirection,
    DLEducationName,
    EmailSubscriptions,
    EmailSubscriptionTypes,
    ExternalDLAccount,
    FindErrorCase,
    FindErrorCaseGroup,
    FindErrorCaseLabel,
    FindErrorCode,
    FindErrorImportBatch,
    GuestAccessAccount,
    ProgrammingLanguage,
    Prompt,
    PromptLabResult,
    PromptLabRun,
    SharedPrompt,
    TaskLanguageStatus,
    TaskSolution,
    Topic,
    UserToEmailDictionary,
    canonical_author,
)

from .helpers import _AdminViewRequestMixin


class ModelStrAndDeleteCoverageTests(TestCase):
    def setUp(self):
        self.User = get_user_model()
        self.student = self.User.objects.create_user(
            username="cov_student", password="x",
            first_name="Иван", last_name="Иванов",
        )
        self.student2 = self.User.objects.create_user(
            username="cov_student2", password="x",
        )

    def test_account_strs(self):
        dl = ExternalDLAccount.objects.create(
            user=self.student, external_user_id="cov-ext-1",
            external_login="cov_login",
        )
        self.assertEqual(str(dl), "cov_student (DL: cov_login)")

        guest = GuestAccessAccount.objects.create(
            user=self.student2, token_hash="a" * 64,
        )
        self.assertEqual(str(guest), "cov_student2 (гость)")

    def test_prompt_override_effective_text(self):
        prompt = Prompt.objects.create(
            prompt_name_ru="Cov override", prompt_text_ru="body",
            prompt_text_override="Реши {language}",
        )
        self.assertEqual(prompt.get_effective_text("", "Python"), "Реши Python")

    def test_arm_prompt_binding_str(self):
        lang = ProgrammingLanguage.objects.create(language_name="CovLang")
        topic = Topic.objects.create(
            topic_name_ru="CovTopic", programming_language=lang,
        )
        prompt = Prompt.objects.create(
            prompt_name_ru="CovPrompt", prompt_text_ru="T", topic=topic,
        )
        with_topic = ArmPromptBinding.objects.create(
            programming_language=lang, topic=topic,
            mode=ArmPromptBinding.MODE_SOLVE, prompt=prompt,
        )
        self.assertIn("CovTopic", str(with_topic))
        self.assertIn("→ CovPrompt", str(with_topic))

        language_level = ArmPromptBinding.objects.create(
            programming_language=lang, topic=None,
            mode=ArmPromptBinding.MODE_FIND_ERROR, prompt=prompt,
        )
        self.assertIn("(весь язык)", str(language_level))

    def test_find_error_models_and_code_delete(self):
        from ai.services.find_error_catalog import CATALOG_CACHE_KEY

        batch = FindErrorImportBatch.objects.create()
        self.assertIn(f"#{batch.pk}", str(batch))

        group = FindErrorCaseGroup.objects.create(
            name="CovGroup", source_ref="cov/group-1",
        )
        self.assertEqual(str(group), "CovGroup")
        unnamed = FindErrorCaseGroup.objects.create(
            name="", source_ref="cov/group-empty",
        )
        self.assertEqual(str(unnamed), f"Группа #{unnamed.pk}")

        case = FindErrorCase.objects.create(
            group=group, name="Case1", source_ref="cov/case-1",
            code="int main() { return 0; }",
        )
        self.assertEqual(str(case), "CovGroup / Case1")

        code_obj = FindErrorCode.objects.create(code=65535, label="Cov error")
        self.assertEqual(str(code_obj), "error_65535: Cov error")
        cache.set(CATALOG_CACHE_KEY, ["cached"], 60)
        code_obj.delete()
        self.assertIsNone(cache.get(CATALOG_CACHE_KEY))

        label = FindErrorCaseLabel.objects.create(case=case, code=7)
        self.assertEqual(str(label), "error_7")

    def test_lab_and_task_models_str(self):
        run = PromptLabRun.objects.create(run_id="cov-lab-1")
        self.assertEqual(str(run), "cov-lab-1 (Выполняется)")

        result = PromptLabResult.objects.create(
            run=run, model_key="m1", case_name="C1",
        )
        self.assertEqual(str(result), "m1 × C1")

        solution = TaskSolution.objects.create(task_node_id=77, code="x")
        self.assertEqual(str(solution), "Задача 77 (-): pending")

        status = TaskLanguageStatus.objects.create(
            course_id=1, node_id=77, programming_language_id=3,
        )
        self.assertIn("Курс 1, задача 77, язык 3", str(status))

    def test_app_settings_delete_invalidates_cache(self):
        settings_obj = AIAppSettings.objects.get(pk=1)
        cache.set(AIAppSettings.CACHE_KEY, "stale", 60)
        cache.set(AIAppSettings.NAV_URL_CACHE_KEY, "stale-nav", 60)
        settings_obj.delete()
        self.assertIsNone(cache.get(AIAppSettings.CACHE_KEY))
        self.assertIsNone(cache.get(AIAppSettings.NAV_URL_CACHE_KEY))

    def test_model_health_and_request_log_str(self):
        window = date(2030, 1, 2)
        health_run = AIModelHealthRun.objects.create(window_date=window)
        self.assertEqual(str(health_run), "2030-01-02 (running)")

        availability = AIModelAvailability.objects.create(
            model_key="cov-model", model_title="Cov Model", window_date=window,
        )
        self.assertEqual(str(availability), "cov-model: down")

        log = AIRequestLog.objects.create(
            sent_at=timezone.now(), user_full_name="Иванов Иван",
            mode=AIRequestLog.MODE_CHAT,
        )
        self.assertIn("Иванов Иван", str(log))

        pin = AIPinnedBatchRun.objects.create(user=self.student, log=log)
        self.assertEqual(str(pin), f"{self.student.pk} → log {log.pk}")

    def test_dev_task_models_str(self):
        direction = DevTaskDirection.objects.create(
            code="cov-direction", label="Направление",
        )
        self.assertEqual(str(direction), "Направление")

        taken = AIDevTask.objects.create(
            title="Взятая задача", priority_no=1, taken_by=self.student,
        )
        self.assertIn("№1", str(taken))
        self.assertIn(f"взял {self.student.pk}", str(taken))

        untaken = AIDevTask.objects.create(
            title="Без номера", kind=AIDevTask.Kind.WISH,
        )
        self.assertEqual(str(untaken), "[wish без номера] Без номера")

        grant = AIDevTaskDeveloperGrant.objects.create(user=self.student2)
        self.assertEqual(
            str(grant), f"авто-роль Разработчик: user {self.student2.pk}",
        )

    def test_access_group_models_str(self):
        perm = AIAdminGroupPermission.objects.create(
            key="page.cov_test_perm", label="Cov permission",
        )
        self.assertEqual(str(perm), "page.cov_test_perm")

        group = AIAccessGroup.objects.create(name="Cov Access Group")
        self.assertEqual(str(group), "Cov Access Group")

    def test_course_tree_and_model_test_models_str(self):
        tree = AICourseTreeCache.objects.create(
            course_id=987654, task_count=3,
        )
        self.assertEqual(str(tree), "course 987654 · 3 задач")

        run = AIModelTestRun.objects.create(run_id="cov-run-1")
        self.assertEqual(str(run), "cov-run-1 (running)")

        result = AIModelTestResult.objects.create(
            run=run, model_key="m1", model_title="Cov Model",
        )
        self.assertEqual(str(result), "cov-run-1 / Cov Model — ok")

        stats = AIModelStats.objects.create(model_key="cov-model")
        self.assertEqual(str(stats), "cov-model")

    def test_author_models_and_canonical_author(self):
        canonical = AuthorNickCanonical.objects.create(nick="cov-nick")
        self.assertEqual(str(canonical), "cov-nick")

        alias = AuthorAlias.objects.create(
            nick="cov-alias", full_name="Иванов Иван", group="ИТП-31",
        )
        self.assertEqual(str(alias), "cov-alias — Иванов Иван (ИТП-31)")

        self.assertEqual(canonical_author(""), "")
        self.assertIsNone(canonical_author(None))

    def test_education_wizard_user_model_and_requests_str(self):
        education = DLEducationName.objects.create(
            kind=DLEducationName.KIND_SCHOOL, key="cov-school-1", title="ГГУ",
        )
        self.assertEqual(str(education), "ГГУ [cov-school-1]")

        seen = AIWizardSeen.objects.create(user=self.student, scope="chat")
        self.assertEqual(str(seen), f"{self.student.pk} / chat v1")

        user_model = AIUserModel.objects.create(
            user=self.student, title="Cov Model", model_id="cov/model-1",
        )
        self.assertEqual(
            str(user_model),
            f"Cov Model (cov/model-1) — {self.student.pk}",
        )

        request_obj = AIDLApiRequest.objects.create(
            user=self.student, user_full_name="Иванов Иван",
            description="x" * 100,
        )
        self.assertTrue(str(request_obj).startswith("Иванов Иван: "))
        self.assertEqual(len(str(request_obj).split(": ", 1)[1]), 60)

    def test_email_models_str(self):
        dictionary = UserToEmailDictionary.objects.create(
            user="Иванов Иван", email="ivanov@example.com",
        )
        self.assertEqual(str(dictionary), "Иванов Иван [ivanov@example.com]")

        subscription = EmailSubscriptions.objects.create(
            user="Иванов Иван",
            subscription_type=EmailSubscriptionTypes.UPDATE_REPORT,
        )
        self.assertEqual(
            str(subscription),
            "Иванов Иван — Получение обновления: Подписан",
        )


class PromptFormCoverageTests(TestCase):
    def setUp(self):
        from ai.admin.forms import PromptForm

        self.PromptForm = PromptForm
        self.lang_a = ProgrammingLanguage.objects.create(language_name="CovA")
        self.lang_b = ProgrammingLanguage.objects.create(language_name="CovB")
        self.topic_a = Topic.objects.create(
            topic_name_ru="Topic A", programming_language=self.lang_a,
        )
        self.topic_b = Topic.objects.create(
            topic_name_ru="Topic B", programming_language=self.lang_b,
        )
        self.orphan_topic = Topic.objects.create(
            topic_name_ru="Orphan Topic", programming_language=None,
        )

    def test_subclass_without_topic_fields_returns_early(self):
        from ai.admin.forms import PromptForm

        class NoTopicPromptForm(PromptForm):
            class Meta(PromptForm.Meta):
                fields = (
                    "mode", "programming_language",
                    "prompt_name_ru", "prompt_name_en", "prompt_name_fr",
                    "prompt_text_ru", "prompt_text_en", "prompt_text_fr",
                )

        form = NoTopicPromptForm(data={})
        self.assertFalse(form.is_valid())
        self.assertNotIn("topic", form.fields)

    def test_unbound_form_topics_queryset_branches(self):
        # No language/topic anywhere -> all topics queryset.
        form = self.PromptForm()
        self.assertEqual(form.fields["topic"].queryset.count(), Topic.objects.count())

        # Saved instance with topic whose language is NULL -> elif branch.
        prompt = Prompt.objects.create(
            topic=self.orphan_topic, prompt_name_ru="P", prompt_text_ru="T",
        )
        form = self.PromptForm(instance=prompt)
        self.assertEqual(
            list(form.fields["topic"].queryset), [self.orphan_topic],
        )

    def test_bound_form_resolves_language_from_topic_and_infers_language(self):
        form = self.PromptForm(data={
            "programming_language": "",
            "topic": str(self.topic_a.id),
            "prompt_name_ru": "P",
            "prompt_text_ru": "T",
            "mode": Prompt.MODE_SOLVE,
        })
        self.assertTrue(form.is_valid(), form.errors)
        self.assertEqual(
            form.cleaned_data["programming_language"], self.lang_a,
        )

    def test_bound_form_no_language_no_topic_returns_none(self):
        form = self.PromptForm(data={})
        self.assertFalse(form.is_valid())
        self.assertIn("topic", form.fields)
        self.assertEqual(form.fields["topic"].queryset.count(), Topic.objects.count())

    def test_topic_without_language_adds_error(self):
        form = self.PromptForm(data={
            "programming_language": "",
            "topic": str(self.orphan_topic.id),
            "prompt_name_ru": "P",
            "prompt_text_ru": "T",
            "mode": Prompt.MODE_SOLVE,
        })
        self.assertFalse(form.is_valid())
        self.assertIn("programming_language", form.errors)

    def test_clean_rejects_topic_of_another_language(self):
        # Обходим фильтрацию queryset в __init__, чтобы тема прошла
        # field-валидацию и mismatch дошёл до clean() (строка 128).
        with patch.object(
            self.PromptForm, "_resolve_selected_language_id", return_value=None,
        ):
            form = self.PromptForm(data={
                "programming_language": str(self.lang_a.id),
                "topic": str(self.topic_b.id),
                "prompt_name_ru": "P",
                "prompt_text_ru": "T",
                "mode": Prompt.MODE_SOLVE,
            })
        self.assertFalse(form.is_valid())
        self.assertIn("topic", form.errors)


class AccessGroupsCoverageTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.su = get_user_model().objects.create_superuser(
            username="cov_groups_su", password="x", email="g@t.com",
        )

    def test_dynamic_permissions_skips_bad_prefix_and_unresolvable_url(self):
        from ai.admin import access_groups

        request = RequestFactory().get("/ai/admin/ai-groups/")
        request.user = self.su
        request.session = {}
        tools = [
            ("Группа", "Объект", "obj", "/ai/admin/", True, "i", "", "action.cov_skip", ()),
            ("Группа", "Битая", "obj", "/__cov_missing_route__/", True, "i", "", "page.cov_missing", ()),
        ]
        with patch.object(
            access_groups.ai_admin_site, "_ai_tool_defs", return_value=tools,
        ):
            dynamic = access_groups._dynamic_page_doc_permissions(request)
        self.assertNotIn("action.cov_skip", dynamic)
        self.assertNotIn("page.cov_missing", dynamic)

    def test_groups_page_invalid_group_query(self):
        from ai.admin.access_groups import admin_access_groups_view

        request = self._admin_request(
            self.su, path="/ai/admin/ai-groups/", data={"group": "abc"},
        )
        response = admin_access_groups_view(request)
        self.assertEqual(response.status_code, 200)

    def test_save_bad_permissions_getlist_falls_back_to_empty(self):
        from ai.admin import access_groups
        from ai.models import AIAccessGroup

        class BadPost:
            def get(self, key, default=None):
                return {"name": "CovBadPostGroup"}.get(key, default)

            def getlist(self, key):
                raise RuntimeError("broken POST")

        request = SimpleNamespace(
            method="POST", user=self.su, session={}, POST=BadPost(),
        )
        with patch.object(
            access_groups, "_dynamic_page_doc_permissions", return_value={},
        ):
            response = access_groups.admin_access_group_save_view(request, 0)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(AIAccessGroup.objects.filter(name="CovBadPostGroup").exists())

    def test_save_missing_group_and_empty_name(self):
        from ai.admin.access_groups import admin_access_group_save_view
        from ai.models import AIAccessGroup

        request = self._admin_request(
            self.su, method="post", path="/ai/admin/ai-groups/99999/save/",
            data={"name": "X"},
        )
        response = admin_access_group_save_view(request, 99999)
        self.assertEqual(response.status_code, 404)

        group = AIAccessGroup.objects.create(name="CovEmptyName")
        request = self._admin_request(
            self.su, method="post", path=f"/ai/admin/ai-groups/{group.pk}/save/",
            data={"name": ""},
        )
        response = admin_access_group_save_view(request, group.pk)
        self.assertEqual(response.status_code, 403)

    def test_member_toggle_invalid_user_id(self):
        from ai.admin.access_groups import admin_access_group_member_toggle_view
        from ai.models import AIAccessGroup

        group = AIAccessGroup.objects.create(name="CovToggleGroup")
        request = self._admin_request(
            self.su, method="post",
            path=f"/ai/admin/ai-groups/{group.pk}/members/toggle/",
            data={"user_id": "abc"},
        )
        response = admin_access_group_member_toggle_view(request, group.pk)
        self.assertEqual(response.status_code, 400)


class PinnedCoverageTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.su = get_user_model().objects.create_superuser(
            username="cov_pin_su", password="x", email="p@t.com",
        )
        self.plain = get_user_model().objects.create_user(
            username="cov_pin_plain", password="x",
        )
        self.log = AIRequestLog.objects.create(
            user=self.su, source="arm", mode="batch_solve",
            message="Batch solve run " + "a" * 32,
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )

    def _factory_request(self, method, path, user, data=None):
        request = getattr(self.factory, method)(path, data=data or {})
        request.user = user
        request.session = {}
        return request

    def test_toggle_get_method_405(self):
        from ai.admin.pinned import admin_pinned_run_toggle_view

        request = self._factory_request("get", "/x/1/pin/", self.su)
        response = admin_pinned_run_toggle_view(request, self.log.pk)
        self.assertEqual(response.status_code, 405)

    def test_toggle_no_access_403_and_missing_log_404(self):
        from ai.admin.pinned import admin_pinned_run_toggle_view

        request = self._factory_request("post", "/x/1/pin/", self.plain)
        response = admin_pinned_run_toggle_view(request, self.log.pk)
        self.assertEqual(response.status_code, 403)

        request = self._factory_request("post", "/x/99999/pin/", self.su)
        response = admin_pinned_run_toggle_view(request, 99999)
        self.assertEqual(response.status_code, 404)

    def test_toggle_pin_id_validation_and_missing_pin(self):
        from ai.admin.pinned import admin_pinned_run_toggle_view

        request = self._factory_request(
            "post", f"/x/{self.log.pk}/pin/", self.su,
            data={"pin_id": "abc"},
        )
        response = admin_pinned_run_toggle_view(request, self.log.pk)
        self.assertEqual(response.status_code, 400)

        request = self._factory_request(
            "post", f"/x/{self.log.pk}/pin/", self.su,
            data={"pin_id": "999999"},
        )
        response = admin_pinned_run_toggle_view(request, self.log.pk)
        self.assertEqual(response.status_code, 404)

    def test_toggle_lab_log_without_lab_run_returns_400(self):
        from ai.admin.pinned import admin_pinned_run_toggle_view

        lab_log = AIRequestLog.objects.create(
            user=self.su, source="arm", mode=AIRequestLog.MODE_FIND_ERROR_BATCH,
            lab_run_id="missing-lab-run",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        request = self._factory_request(
            "post", f"/x/{lab_log.pk}/pin/", self.su,
        )
        response = admin_pinned_run_toggle_view(request, lab_log.pk)
        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content)
        self.assertIn("стёрт", data["message"])


class GuestModeCoverageTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.User = get_user_model()

    def test_view_as_group_invalid_session_pk(self):
        from ai.admin.guest_mode import SESSION_KEY, view_as_group

        request = SimpleNamespace(
            user=SimpleNamespace(), session={SESSION_KEY: "not-an-int"},
        )
        self.assertIsNone(view_as_group(request))

    def test_apply_view_as_user_invalid_session_pk_ignored(self):
        from ai.admin.guest_mode import SESSION_KEY, apply_view_as_user

        user = SimpleNamespace(is_superuser=True)
        request = SimpleNamespace(user=user, session={SESSION_KEY: "not-an-int"})
        apply_view_as_user(request)
        self.assertFalse(hasattr(user, "_ai_view_as_group_pk"))

    def test_groups_view_non_superuser_forbidden(self):
        from ai.admin.guest_mode import admin_view_as_groups_view

        staff = self.User.objects.create_user(
            username="cov_viewas_staff", password="x", is_staff=True,
        )
        request = self._admin_request(
            staff, path="/ai/admin/view-as/groups/",
        )
        with patch(
            "ai.admin.site.get_external_user_id_from_request",
            return_value="12345",
        ):
            response = admin_view_as_groups_view(request)
        self.assertEqual(response.status_code, 403)

    def test_select_view_invalid_group_id(self):
        from ai.admin.guest_mode import admin_view_as_select_view

        su = self.User.objects.create_superuser(
            username="cov_viewas_su", password="x", email="v@t.com",
        )
        request = self._admin_request(
            su, method="post", path="/ai/admin/view-as/select/",
            data={"group_id": "abc"},
        )
        with patch(
            "ai.admin.site.get_external_user_id_from_request",
            return_value="12345",
        ):
            response = admin_view_as_select_view(request)
        self.assertEqual(response.status_code, 400)


class CheckAiCoverageTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.su = get_user_model().objects.create_superuser(
            username="cov_checkai_su", password="x", email="c@t.com",
        )

    def test_decode_uploaded_text_encodings(self):
        from ai.admin.check_ai import _decode_uploaded_text

        self.assertEqual(
            _decode_uploaded_text(codecs.BOM_UTF8 + "Привет".encode("utf-8")),
            "Привет",
        )
        self.assertEqual(
            _decode_uploaded_text(
                codecs.BOM_UTF32_LE + "Hi".encode("utf-32-le"),
            ),
            "Hi",
        )
        self.assertEqual(
            _decode_uploaded_text(
                codecs.BOM_UTF16_LE + "Hi".encode("utf-16-le"),
            ),
            "Hi",
        )
        raw = b"\xe9\xe8"
        self.assertEqual(
            _decode_uploaded_text(raw), raw.decode("cp1251"),
        )

    def test_form_validation_branches(self):
        from django.core.files.uploadedfile import SimpleUploadedFile

        from ai.admin.check_ai import CheckAiForm

        both = CheckAiForm(
            data={"text": "hello"},
            files={"file": SimpleUploadedFile("cov.txt", b"world")},
        )
        self.assertFalse(both.is_valid())

        with patch(
            "ai.admin.check_ai._decode_uploaded_text",
            side_effect=UnicodeDecodeError("utf-8", b"x", 0, 1, "bad"),
        ):
            bad_encoding = CheckAiForm(
                data={},
                files={"file": SimpleUploadedFile("cov.bin", b"\xff")},
            )
            self.assertFalse(bad_encoding.is_valid())

        control = CheckAiForm(
            data={},
            files={"file": SimpleUploadedFile("cov.bin", b"abc\x01def")},
        )
        self.assertFalse(control.is_valid())

        surrogate = CheckAiForm(data={"text": "abc\ud800def"})
        self.assertFalse(surrogate.is_valid())

    def test_view_invalid_post_html_and_json(self):
        from django.urls import reverse

        from ai.admin.check_ai import admin_check_ai_view

        request = self._admin_request(
            self.su, method="post", path=reverse("ai_check_ai"),
            data={"text": ""},
        )
        response = admin_check_ai_view(request)
        self.assertEqual(response.status_code, 400)

        request = self._admin_request(
            self.su, method="post",
            path=reverse("ai_check_ai") + "?format=json",
            data={"text": ""},
        )
        response = admin_check_ai_view(request)
        self.assertEqual(response.status_code, 400)
        self.assertIn("errors", json.loads(response.content))


class PromptDefaultsCoverageTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.su = get_user_model().objects.create_superuser(
            username="cov_pd_su", password="x", email="pd@t.com",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="CovPDLang")
        self.topic = Topic.objects.create(
            topic_name_ru="CovPDTopic", programming_language=self.lang,
        )
        self.prompt = Prompt.objects.create(
            prompt_name_ru="CovPDPrompt", prompt_text_ru="T",
            topic=self.topic, mode=Prompt.MODE_SOLVE,
        )
        self.binding = ArmPromptBinding.objects.create(
            programming_language=self.lang, topic=self.topic,
            mode=ArmPromptBinding.MODE_SOLVE, prompt=self.prompt,
        )

    def _post(self, **payload):
        from ai.admin.prompt_defaults import admin_prompt_defaults_view

        request = self._admin_request(
            self.su, method="post", path="/ai/admin/prompt-defaults/",
            data=payload,
        )
        return admin_prompt_defaults_view(request)

    def test_get_edit_and_binding_rows(self):
        from ai.admin.prompt_defaults import admin_prompt_defaults_view

        request = self._admin_request(
            self.su, path="/ai/admin/prompt-defaults/",
            data={"edit": str(self.binding.pk)},
        )
        response = admin_prompt_defaults_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context_data["editing"]["id"], self.binding.pk)
        self.assertEqual(len(response.context_data["bindings"]), 1)

    def test_post_validation_errors(self):
        self.assertEqual(self._post(action="bogus").status_code, 400)
        self.assertEqual(
            self._post(action="delete", binding_id="abc").status_code, 404,
        )
        self.assertEqual(
            self._post(action="save", mode="solve").status_code, 400,
        )
        self.assertEqual(
            self._post(
                action="save", mode="bogus", language_id="1", prompt_id="1",
            ).status_code,
            400,
        )
        self.assertEqual(
            self._post(
                action="save", mode="solve", language_id="1",
                topic_id="abc", prompt_id="1",
            ).status_code,
            404,
        )
        self.assertEqual(
            self._post(
                action="save", mode="solve", language_id="1",
                topic_id="999999", prompt_id="1",
            ).status_code,
            404,
        )
        self.assertEqual(
            self._post(
                action="save", mode="solve",
                language_id=str(self.lang.pk), prompt_id="999999",
            ).status_code,
            404,
        )

    def test_post_integrity_error_returns_400(self):
        with patch.object(
            ArmPromptBinding.objects, "update_or_create",
            side_effect=IntegrityError("duplicate"),
        ):
            response = self._post(
                action="save", mode="solve",
                language_id=str(self.lang.pk),
                topic_id=str(self.topic.pk),
                prompt_id=str(self.prompt.pk),
            )
        self.assertEqual(response.status_code, 400)
        data = json.loads(response.content)
        self.assertFalse(data["ok"])


class AdminModelQuerysetCoverageTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.su = get_user_model().objects.create_superuser(
            username="cov_admin_models_su", password="x", email="am@t.com",
        )

    def test_prompt_admin_fieldsets_superuser(self):
        from ai.admin.models import PromptAdmin
        from ai.admin.site import ai_admin_site

        admin_obj = PromptAdmin(Prompt, ai_admin_site)
        request = self._admin_request(self.su)
        fieldsets = admin_obj.get_fieldsets(request, None)
        self.assertEqual(len(fieldsets), 3)
        self.assertEqual(fieldsets[-1][0], "Доступ")

    def test_shared_prompt_admin_get_queryset(self):
        from ai.admin.models import SharedPromptAdmin
        from ai.admin.site import ai_admin_site

        shared = SharedPrompt.objects.create(
            prompt_name_ru="CovShared", prompt_text_ru="T", owner=self.su,
        )
        request = self._admin_request(self.su)
        admin_obj = SharedPromptAdmin(SharedPrompt, ai_admin_site)
        rows = list(admin_obj.get_queryset(request))
        self.assertIn(shared.pk, [row.pk for row in rows])

    def test_education_admin_get_queryset_annotates_school_title(self):
        from ai.admin.models import DLEducationNameAdmin

        DLEducationName.objects.create(
            kind=DLEducationName.KIND_SCHOOL, key="CovS1", title="ГГУ",
        )
        group = DLEducationName.objects.create(
            kind=DLEducationName.KIND_GROUP, key="CovG1", title="ИТП-31",
            school="CovS1",
        )
        admin_obj = DLEducationNameAdmin(DLEducationName, None)
        request = self._admin_request(self.su)
        rows = list(admin_obj.get_queryset(request))
        group_row = next(row for row in rows if row.pk == group.pk)
        self.assertEqual(group_row._ai_school_title, "ГГУ")


class TestDataCoverageTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.User = get_user_model()

    def test_pick_identity_fallbacks_and_pick_mode(self):
        from ai.admin.test_data import view as td_view

        user = self.User.objects.create_user(
            username="cov_td_user", password="x",
        )
        identity = td_view.pick_identity(SimpleNamespace(user=user))
        self.assertEqual(identity["user"], user)

        self.User.objects.all().delete()
        anon = SimpleNamespace(is_authenticated=False)
        identity = td_view.pick_identity(SimpleNamespace(user=anon))
        self.assertIsNone(identity["user"])

        with patch(
            "ai.admin.test_data.view.random.choice",
            side_effect=lambda seq: seq[0],
        ):
            mode = td_view.pick_mode()
        self.assertIn(mode, {
            AIRequestLog.MODE_CHAT, AIRequestLog.MODE_SOLVE,
            AIRequestLog.MODE_FIND_ERROR, AIRequestLog.MODE_TESTING,
        })

    def test_emit_error_branch_and_non_xhr_redirect(self):
        from ai.admin.test_data import test_data_emit_request_view

        su = self.User.objects.create_superuser(
            username="cov_td_su", password="x", email="td@t.com",
        )
        request = self.factory.post(
            "/ai/admin/test_data/emit_request/",
            HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        request.user = su
        with patch(
            "ai.admin.test_data.view.random.random", return_value=0.0,
        ), patch(
            "ai.admin.test_data.view.pick_mode",
            return_value=AIRequestLog.MODE_CHAT,
        ):
            response = test_data_emit_request_view(request)
        self.assertEqual(response.status_code, 200)
        log = AIRequestLog.objects.order_by("-pk").first()
        self.assertEqual(log.status, AIRequestLog.STATUS_ERROR)

        request = self.factory.post(
            "/ai/admin/test_data/emit_request/",
            HTTP_REFERER="/ai/admin/test_data/",
        )
        request.user = su
        with patch(
            "ai.admin.test_data.view.random.random", return_value=0.5,
        ), patch(
            "ai.admin.test_data.view.pick_mode",
            return_value=AIRequestLog.MODE_CHAT,
        ):
            response = test_data_emit_request_view(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.url, "/ai/admin/test_data/")


class EmailAndSerializerCoverageTests(TestCase):
    def test_dolinsky_email(self):
        from ai.admin.emails import funcs

        with patch.object(
            funcs, "get_email_of_user", return_value="dolinsky@example.com",
        ) as mocked:
            self.assertEqual(funcs._dolinsky_email(), "dolinsky@example.com")
        mocked.assert_called_once_with("Долинский Михаил")

    def test_emails_page_can_access_anonymous(self):
        from ai.admin.emails import reg

        request = SimpleNamespace(user=AnonymousUser())
        self.assertFalse(reg.can_access(request))

    def test_shared_prompt_with_dates(self):
        from ai.serializers import shared_prompt_with_dates

        prompt = SharedPrompt.objects.create(
            prompt_name_ru="CovShared", prompt_text_ru="Текст",
        )
        data = shared_prompt_with_dates(prompt, "Русский")
        self.assertEqual(data["id"], prompt.pk)
        self.assertEqual(data["created_at"], prompt.created_at.isoformat())
        self.assertEqual(data["updated_at"], prompt.updated_at.isoformat())
