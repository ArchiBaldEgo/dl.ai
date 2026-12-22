"""Additional branch-coverage tests for ai/admin/models.py."""

from __future__ import annotations

import csv
import io
import json
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib import admin as django_admin
from django.contrib import messages
from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase
from django.urls import reverse

from ai.models import (
    AIAccessGroup,
    AIAppSettings,
    AuthorAlias,
    DLEducationName,
    ExternalDLAccount,
    GuestAccessAccount,
    ProgrammingLanguage,
    Prompt,
    SharedPrompt,
    Task,
    TaskSolution,
    Topic,
    UpdateLog,
)

from .helpers import (
    _AdminViewRequestMixin,
    make_developer,
    make_prompt_developer,
)


def _message_texts(request):
    return [(m.level_tag, str(m)) for m in messages.get_messages(request)]


class AdminAccessBranchTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _grant(self, username, keys, **extra):
        user = self.user_model.objects.create_user(
            username=username, password="x", **extra,
        )
        group = self._view_as_group(f"g-{username}", keys)
        group.users.add(user)
        return user

    def test_staff_only_mixin_key_holder_permissions(self):
        from ai.admin.models import ProgrammingLanguageAdmin
        from ai.admin.site import ai_admin_site

        holder = self._grant(
            "lang-key", ["page.admin", "page.mgmt_language"],
        )
        plain = self.user_model.objects.create_user(
            username="lang-plain", password="x",
        )
        model_admin = ProgrammingLanguageAdmin(ProgrammingLanguage, ai_admin_site)

        holder_request = self._admin_request(holder)
        self.assertTrue(model_admin.has_module_permission(holder_request))
        self.assertTrue(model_admin.has_view_permission(holder_request))
        self.assertTrue(model_admin.has_add_permission(holder_request))
        self.assertTrue(model_admin.has_change_permission(holder_request))
        self.assertTrue(model_admin.has_delete_permission(holder_request))

        plain_request = self._admin_request(plain)
        self.assertFalse(model_admin.has_module_permission(plain_request))
        self.assertFalse(model_admin.has_view_permission(plain_request))
        self.assertFalse(model_admin.has_add_permission(plain_request))
        self.assertFalse(model_admin.has_change_permission(plain_request))
        self.assertFalse(model_admin.has_delete_permission(plain_request))

    def test_aiwizardseen_requires_key_even_for_staff(self):
        from ai.admin.models import AIWizardSeenAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import AIWizardSeen

        staff = self.user_model.objects.create_user(
            username="wiz-staff", password="x", is_staff=True,
        )
        holder = self._grant(
            "wiz-key", ["page.admin", "page.mgmt_wizard_seen"],
        )
        superuser = self.user_model.objects.create_superuser(
            username="wiz-super", password="x", email="w@a.com",
        )
        model_admin = AIWizardSeenAdmin(AIWizardSeen, ai_admin_site)

        staff_request = self._admin_request(staff)
        self.assertFalse(model_admin.has_module_permission(staff_request))
        self.assertFalse(model_admin.has_view_permission(staff_request))

        holder_request = self._admin_request(holder)
        self.assertTrue(model_admin.has_module_permission(holder_request))
        self.assertTrue(model_admin.has_view_permission(holder_request))
        self.assertTrue(model_admin.has_delete_permission(holder_request))
        self.assertFalse(model_admin.has_add_permission(holder_request))
        self.assertFalse(model_admin.has_change_permission(holder_request))

        su_request = self._admin_request(superuser)
        self.assertTrue(model_admin.has_module_permission(su_request))
        self.assertTrue(model_admin.has_view_permission(su_request))
        self.assertTrue(model_admin.has_add_permission(su_request))
        self.assertTrue(model_admin.has_change_permission(su_request))
        self.assertTrue(model_admin.has_delete_permission(su_request))

    def test_update_log_permissions_split_by_keys(self):
        from ai.admin.models import UpdateLogAdmin
        from ai.admin.site import ai_admin_site

        staff = self.user_model.objects.create_user(
            username="upd-staff", password="x", is_staff=True,
        )
        mgmt = self._grant(
            "upd-mgmt", ["page.admin", "page.mgmt_update_log"],
        )
        publisher = self._grant(
            "upd-pub", ["page.admin", "action.updates_publish"],
        )
        model_admin = UpdateLogAdmin(UpdateLog, ai_admin_site)

        staff_request = self._admin_request(staff)
        self.assertTrue(model_admin.has_module_permission(staff_request))
        self.assertTrue(model_admin.has_view_permission(staff_request))
        self.assertFalse(model_admin.has_add_permission(staff_request))
        self.assertFalse(model_admin.has_change_permission(staff_request))
        self.assertFalse(model_admin.has_delete_permission(staff_request))

        mgmt_request = self._admin_request(mgmt)
        self.assertTrue(model_admin.has_module_permission(mgmt_request))
        self.assertFalse(model_admin.has_add_permission(mgmt_request))
        self.assertFalse(model_admin.has_change_permission(mgmt_request))
        self.assertFalse(model_admin.has_delete_permission(mgmt_request))

        publisher_request = self._admin_request(publisher)
        # Без page.mgmt_update_log модуль не виден, но действие публикации
        # открывает change/delete самой записи.
        self.assertFalse(model_admin.has_module_permission(publisher_request))
        self.assertFalse(model_admin.has_add_permission(publisher_request))
        self.assertTrue(model_admin.has_change_permission(publisher_request))
        self.assertTrue(model_admin.has_delete_permission(publisher_request))

    def test_author_alias_readonly_for_non_staff_key_holder(self):
        from ai.admin.models import AuthorAliasAdmin
        from ai.admin.site import ai_admin_site

        staff = self.user_model.objects.create_user(
            username="alias-staff", password="x", is_staff=True,
        )
        holder = self._grant(
            "alias-key", ["page.admin", "page.mgmt_author_alias"],
        )
        model_admin = AuthorAliasAdmin(AuthorAlias, ai_admin_site)
        self.assertEqual(
            model_admin.get_readonly_fields(self._admin_request(staff)), (),
        )
        self.assertEqual(
            model_admin.get_readonly_fields(self._admin_request(holder)),
            ("user",),
        )


class TopicAdminExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.su = get_user_model().objects.create_superuser(
            username="topic-su", password="x", email="t@a.com",
        )
        self.language = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Линейные", programming_language=self.language,
        )

    def _admin(self):
        from ai.admin.models import TopicAdmin
        from ai.admin.site import ai_admin_site
        return TopicAdmin(Topic, ai_admin_site)

    def test_auto_translate_counts_and_warning_level(self):
        request = self._admin_request(self.su, method="post")
        with patch(
            "ai.services.auto_translate.translate_object",
            return_value={
                "topic_name_en": "Linear",
                "topic_name_fr": "skipped: exists",
            },
        ):
            self._admin().auto_translate_selected(
                request, Topic.objects.filter(pk=self.topic.pk),
            )
        self.assertEqual(
            _message_texts(request),
            [("success", "Переведено: 1, пропущено: 1, ошибок: 0")],
        )

    def test_auto_translate_failure_uses_warning(self):
        request = self._admin_request(self.su, method="post")
        with patch(
            "ai.services.auto_translate.translate_object",
            return_value={"topic_name_en": "failed"},
        ):
            self._admin().auto_translate_selected(
                request, Topic.objects.filter(pk=self.topic.pk),
            )
        self.assertEqual(
            _message_texts(request),
            [("warning", "Переведено: 0, пропущено: 0, ошибок: 1")],
        )


class PromptFilterExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.su = self.user_model.objects.create_superuser(
            username="filter-su", password="x", email="f@a.com",
        )
        self.staff = self.user_model.objects.create_user(
            username="filter-staff", password="x", is_staff=True,
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")

    def _filter(self, cls, user, params=None):
        from ai.admin.models import PromptAdmin
        params = params or {}
        request = self._admin_request(
            user, path="/ai/admin/ai/prompt/", data=params,
        )
        filter_params = {
            key: value if isinstance(value, list) else [value]
            for key, value in params.items()
        }
        return cls(request, filter_params, Prompt, PromptAdmin(Prompt, AdminSite()))

    def test_user_id_filter_lookups_only_for_superuser(self):
        from ai.admin.models import PromptUserIdFilter

        self.assertEqual(
            PromptUserIdFilter(self._admin_request(self.staff), {},
                              Prompt, MagicMock()).lookups(
                self._admin_request(self.staff), MagicMock(),
            ),
            (),
        )
        with patch("ai.admin.models.prompt_filter_users", return_value=[("1", "A")]):
            self.assertEqual(
                self._filter(PromptUserIdFilter, self.su).lookups(
                    self._admin_request(self.su), MagicMock(),
                ),
                [("1", "A")],
            )

    def test_user_id_filter_empty_value_returns_same_queryset(self):
        from ai.admin.models import PromptUserIdFilter

        flt = self._filter(PromptUserIdFilter, self.su)
        qs = Prompt.objects.all()
        self.assertIs(flt.queryset(self._admin_request(self.su), qs), qs)

    def test_mine_filter_non_one_value_returns_same_queryset(self):
        from ai.admin.models import PromptMineFilter

        flt = self._filter(PromptMineFilter, self.su, {"mine": "0"})
        qs = Prompt.objects.all()
        self.assertIs(flt.queryset(self._admin_request(self.su), qs), qs)

    def test_topic_filter_active_language_validation(self):
        from ai.admin.models import PromptTopicFilter

        self.assertIsNone(PromptTopicFilter._active_language(
            SimpleNamespace(GET={"lang": "abc"}),
        ))
        self.assertIsNone(PromptTopicFilter._active_language(
            SimpleNamespace(GET={}),
        ))
        self.assertEqual(PromptTopicFilter._active_language(
            SimpleNamespace(GET={"lang": " 12 "}),
        ), "12")

    def test_topic_filter_missing_active_topic_not_added(self):
        from ai.admin.models import PromptTopicFilter

        flt = self._filter(PromptTopicFilter, self.su, {"topic": "999999"})
        with patch(
            "ai.admin.models.prompt_filter_topics", return_value=[],
        ), patch(
            "ai.admin.models.prompt_filter_topic_label", return_value=None,
        ), patch(
            "ai.admin.models.prompts_have_untopiced", return_value=False,
        ):
            self.assertEqual(flt.lookups(self._admin_request(self.su), MagicMock()), [])

    def test_topic_filter_active_topic_label_and_none_choice(self):
        from ai.admin.models import _TOPIC_NONE, PromptTopicFilter

        flt = self._filter(PromptTopicFilter, self.su, {"topic": "999999"})
        with patch(
            "ai.admin.models.prompt_filter_topics", return_value=[],
        ), patch(
            "ai.admin.models.prompt_filter_topic_label", return_value="Чужая тема",
        ), patch(
            "ai.admin.models.prompts_have_untopiced", return_value=True,
        ):
            choices = flt.lookups(self._admin_request(self.su), MagicMock())
        self.assertEqual(
            choices,
            [("999999", "Чужая тема"), (_TOPIC_NONE, "— без темы (на весь язык)")],
        )

    def test_topic_filter_queryset_empty_returns_same(self):
        from ai.admin.models import PromptTopicFilter

        flt = self._filter(PromptTopicFilter, self.su)
        qs = Prompt.objects.all()
        self.assertIs(flt.queryset(self._admin_request(self.su), qs), qs)

    def test_language_filter_queryset_empty_returns_same(self):
        from ai.admin.models import PromptLanguageFilter

        flt = self._filter(PromptLanguageFilter, self.su)
        qs = Prompt.objects.all()
        self.assertIs(flt.queryset(self._admin_request(self.su), qs), qs)


class PromptAddEditorFormExtraTests(TestCase):
    def test_editor_form_active_users_and_widget_choices(self):
        from ai.admin.models import PromptAddEditorForm, PromptEditorAutocomplete
        from django.contrib.admin.widgets import AutocompleteSelect

        active = get_user_model().objects.create_user(
            username="form-active", password="x",
        )
        inactive = get_user_model().objects.create_user(
            username="form-inactive", password="x", is_active=False,
        )
        form = PromptAddEditorForm()
        field = form.fields["editor"]
        self.assertIsInstance(field.widget, AutocompleteSelect)
        self.assertEqual(field.widget.choices, field.choices)
        self.assertTrue(field.queryset.filter(pk=active.pk).exists())
        self.assertFalse(field.queryset.filter(pk=inactive.pk).exists())
        # Рендер формы не падает на optgroups.
        self.assertIn("editor", form.as_p())

    def test_editor_autocomplete_url(self):
        from ai.admin.models import PromptEditorAutocomplete

        widget = PromptEditorAutocomplete(Prompt._meta.get_field("editors"), AdminSite())
        self.assertEqual(widget.get_url(), reverse("admin:ai_prompt_editor_search"))


class PromptAdminActionExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.su = self.user_model.objects.create_superuser(
            username="pact-su", password="x", email="p@a.com",
        )
        self.owner = self.user_model.objects.create_user(
            username="pact-owner", password="x",
        )
        self.editor = self.user_model.objects.create_user(
            username="pact-editor", password="x",
        )
        self.prompt = Prompt.objects.create(
            prompt_name_ru="Промпт",
            prompt_text_ru="Текст",
            prompt_name_en="Prompt",
            prompt_text_en="",
            mode=Prompt.MODE_FIND_ERROR,
            owner=self.owner,
        )

    def _admin(self):
        from ai.admin.models import PromptAdmin
        from ai.admin.site import ai_admin_site
        return PromptAdmin(Prompt, ai_admin_site)

    def test_set_mode_actions_update_mode_and_bump_catalog(self):
        admin_obj = self._admin()
        request = self._admin_request(self.su, method="post")
        with patch("ai.services.cache_epochs.bump_epoch") as bump:
            admin_obj.set_mode_solve(request, Prompt.objects.filter(pk=self.prompt.pk))
        self.assertEqual(
            Prompt.objects.get(pk=self.prompt.pk).mode, Prompt.MODE_SOLVE,
        )
        bump.assert_called_with("prompt_meta")
        self.assertIn(
            ("info", "Выбранным промптам назначен режим «Реши задачу»."),
            _message_texts(request),
        )

        request2 = self._admin_request(self.su, method="post")
        with patch("ai.services.cache_epochs.bump_epoch") as bump:
            admin_obj.set_mode_find_error(
                request2, Prompt.objects.filter(pk=self.prompt.pk),
            )
        self.assertEqual(
            Prompt.objects.get(pk=self.prompt.pk).mode, Prompt.MODE_FIND_ERROR,
        )
        bump.assert_called_with("prompt_meta")
        self.assertIn(
            ("info", "Выбранным промптам назначен режим «В чём ошибка»."),
            _message_texts(request2),
        )

    def test_auto_translate_counts_skipped_and_failed(self):
        request = self._admin_request(self.su, method="post")
        with patch(
            "ai.services.auto_translate.translate_object",
            return_value={
                "prompt_name_en": "Prompt",
                "prompt_text_en": "skipped: same",
                "prompt_text_fr": "failed",
            },
        ):
            self._admin().auto_translate_selected(
                request, Prompt.objects.filter(pk=self.prompt.pk),
            )
        self.assertEqual(
            _message_texts(request),
            [("warning", "Переведено: 1, пропущено: 1, ошибок: 1")],
        )

    def test_export_prompts_csv_language_fallbacks(self):
        lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        topic = Topic.objects.create(
            topic_name_ru="Циклы", programming_language=lang,
        )
        with_topic = Prompt.objects.create(
            prompt_name_ru="С темой", prompt_text_ru="A",
            topic=topic, owner=self.owner,
        )
        with_own_lang = Prompt.objects.create(
            prompt_name_ru="Своя", prompt_text_ru="B",
            programming_language=lang,
        )
        bare = Prompt.objects.create(
            prompt_name_ru="Пусто", prompt_text_ru="C",
        )
        response = self._admin().export_prompts_csv(
            self._admin_request(self.su),
            Prompt.objects.filter(
                pk__in=[with_topic.pk, with_own_lang.pk, bare.pk],
            ),
        )
        self.assertEqual(response["Content-Type"], "text/csv")
        self.assertIn(
            "prompts.csv", response["Content-Disposition"],
        )
        rows = list(csv.reader(io.StringIO(response.content.decode("utf-8"))))
        by_id = {row[0]: row for row in rows[1:]}
        self.assertEqual(by_id[str(with_topic.pk)][2], "Pascal")
        self.assertEqual(by_id[str(with_topic.pk)][3], "Циклы")
        self.assertEqual(by_id[str(with_topic.pk)][4], str(self.owner.pk))
        self.assertEqual(by_id[str(with_own_lang.pk)][2], "Pascal")
        self.assertEqual(by_id[str(with_own_lang.pk)][3], "")
        self.assertEqual(by_id[str(with_own_lang.pk)][4], "")
        self.assertEqual(by_id[str(with_own_lang.pk)][5], "")
        self.assertEqual(by_id[str(bare.pk)][2], "")

    def test_save_model_change_keeps_owner_and_adds_editor(self):
        owner = self.user_model.objects.create_user(
            username="pact-owner2", password="x",
        )
        editor = self.user_model.objects.create_user(
            username="pact-edit2", password="x",
        )
        prompt = Prompt.objects.create(
            prompt_name_ru="Чужой", prompt_text_ru="t", owner=owner,
        )
        request = self._admin_request(editor)
        self._admin().save_model(request, prompt, form=None, change=True)
        prompt.refresh_from_db()
        self.assertEqual(prompt.owner_id, owner.pk)
        self.assertTrue(prompt.editors.filter(pk=editor.pk).exists())

    def test_save_model_superuser_does_not_become_editor(self):
        prompt = Prompt.objects.create(
            prompt_name_ru="Новый", prompt_text_ru="t",
        )
        request = self._admin_request(self.su)
        self._admin().save_model(request, prompt, form=None, change=False)
        prompt.refresh_from_db()
        self.assertEqual(prompt.owner_id, self.su.pk)
        self.assertFalse(prompt.editors.filter(pk=self.su.pk).exists())

    def test_permission_branches_prompt_admin_keys(self):
        from ai.admin.permissions import user_has_key  # noqa: F401

        key_user = self.user_model.objects.create_user(
            username="pact-key", password="x",
        )
        group = self._view_as_group(
            "prompt-all",
            [
                "page.admin", "page.prompt_admin",
                "page.prompt_admin_all", "page.prompt_admin.edit_others",
            ],
        )
        group.users.add(key_user)
        request = self._admin_request(key_user)
        admin_obj = self._admin()
        self.assertTrue(admin_obj.has_module_permission(request))
        self.assertTrue(admin_obj.has_view_permission(request))
        self.assertTrue(admin_obj.has_add_permission(request))
        # page.prompt_admin_all открывает просмотр чужих, но удаление по-прежнему
        # только staff/superuser/prompt-developer (ветка has_delete).
        self.assertFalse(admin_obj.has_delete_permission(request, None))
        self.assertFalse(admin_obj.has_delete_permission(request, self.prompt))
        self.assertTrue(admin_obj.has_change_permission(request, self.prompt))

        plain = self.user_model.objects.create_user(
            username="pact-plain", password="x",
        )
        plain_request = self._admin_request(plain)
        self.assertFalse(admin_obj.has_module_permission(plain_request))
        self.assertFalse(admin_obj.has_view_permission(plain_request))
        self.assertFalse(admin_obj.has_delete_permission(plain_request))
        self.assertFalse(admin_obj.has_delete_permission(plain_request, self.prompt))

    def test_get_readonly_fields_staff_is_empty(self):
        request = self._admin_request(
            self.user_model.objects.create_user(
                username="pact-staff", password="x", is_staff=True,
            ),
        )
        self.assertEqual(self._admin().get_readonly_fields(request, self.prompt), ())

    def test_editor_search_method_and_dl_id_format(self):
        admin_obj = self._admin()
        post_request = self._admin_request(
            self.su, method="post", path="/ai/admin/ai/prompt/editor-search/",
        )
        self.assertEqual(admin_obj.editor_search_view(post_request).status_code, 405)

        get_request = self._admin_request(
            self.su, path="/ai/admin/ai/prompt/editor-search/",
            data={"term": "x"},
        )
        with patch(
            "ai.admin.models.search_users_for_sharing",
            return_value=[
                {"id": 1, "display": "Иван Иванов", "dl_id": "42"},
                {"id": 2, "display": "Пётр Петров", "dl_id": ""},
            ],
        ):
            response = admin_obj.editor_search_view(get_request)
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload["results"][0]["text"], "Иван Иванов (42)")
        self.assertEqual(payload["results"][1]["text"], "Пётр Петров")

    def test_admin_translate_field_view_validation_branches(self):
        admin_obj = self._admin()

        get_request = self._admin_request(
            self.su, path="/ai/admin/ai/prompt/translate-field/",
        )
        response = admin_obj.admin_translate_field_view(get_request)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            json.loads(response.content)["error"], "Метод не поддерживается",
        )

        plain = self.user_model.objects.create_user(
            username="pact-plain2", password="x",
        )
        denied = self._admin_request(
            plain, method="post", path="/ai/admin/ai/prompt/translate-field/",
            data={"text": "Привет", "target": "en"},
        )
        response = admin_obj.admin_translate_field_view(denied)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(
            json.loads(response.content)["error"],
            "Нет прав на редактирование промптов",
        )

        bad_target = self._admin_request(
            self.su, method="post", path="/ai/admin/ai/prompt/translate-field/",
            data={"text": "Привет", "target": "de"},
        )
        response = admin_obj.admin_translate_field_view(bad_target)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["error"], "Неизвестный целевой язык",
        )

        empty = self._admin_request(
            self.su, method="post", path="/ai/admin/ai/prompt/translate-field/",
            data={"text": "   ", "target": "en"},
        )
        response = admin_obj.admin_translate_field_view(empty)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            json.loads(response.content)["error"], "Нет текста для перевода",
        )

        unavailable = self._admin_request(
            self.su, method="post", path="/ai/admin/ai/prompt/translate-field/",
            data={"text": "Привет", "target": "en"},
        )
        with patch(
            "ai.services.auto_translate.translate_text", return_value="",
        ):
            response = admin_obj.admin_translate_field_view(unavailable)
        self.assertEqual(response.status_code, 502)

        success = self._admin_request(
            self.su, method="post", path="/ai/admin/ai/prompt/translate-field/",
            data={"text": "Привет", "target": "en"},
        )
        with patch(
            "ai.services.auto_translate.translate_text", return_value="Hello",
        ):
            response = admin_obj.admin_translate_field_view(success)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            json.loads(response.content), {"success": True, "text": "Hello"},
        )

    def test_programming_language_owner_and_short_text_display(self):
        admin_obj = self._admin()
        lang = ProgrammingLanguage.objects.create(language_name="Python")
        topic = Topic.objects.create(
            topic_name_ru="Тема", programming_language=lang,
        )
        with_topic = Prompt.objects.create(
            prompt_name_ru="A", prompt_text_ru="x", topic=topic,
        )
        own_lang = Prompt.objects.create(
            prompt_name_ru="B", prompt_text_ru="x", programming_language=lang,
        )
        bare = Prompt.objects.create(prompt_name_ru="C", prompt_text_ru="x" * 150)
        self.assertEqual(admin_obj.programming_language_name(with_topic), "Python")
        self.assertEqual(admin_obj.programming_language(own_lang), "Python")
        self.assertEqual(admin_obj.programming_language_name(bare), "-")
        self.assertEqual(admin_obj.owner_user_id(bare), "-")
        self.assertEqual(admin_obj.owner_username(bare), "-")
        self.assertEqual(admin_obj.short_prompt_text(bare), "x" * 100 + "...")
        short = Prompt.objects.create(prompt_name_ru="D", prompt_text_ru="short")
        self.assertEqual(admin_obj.short_prompt_text(short), "short")


class SharedPromptAdminExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.su = get_user_model().objects.create_superuser(
            username="sp-su", password="x", email="s@a.com",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.shared = SharedPrompt.objects.create(
            prompt_name_ru="Общий", prompt_text_ru="Текст", mode="",
        )

    def _admin(self):
        from ai.admin.models import SharedPromptAdmin
        from ai.admin.site import ai_admin_site
        return SharedPromptAdmin(SharedPrompt, ai_admin_site)

    def test_language_list_owner_and_fieldsets(self):
        admin_obj = self._admin()
        self.assertEqual(admin_obj.language_list(self.shared), "Все языки")
        self.assertEqual(admin_obj.owner_username(self.shared), "-")

        other = SharedPrompt.objects.create(
            prompt_name_ru="С языком", prompt_text_ru="t",
            owner=self.su,
        )
        other.programming_languages.add(self.lang)
        self.assertEqual(admin_obj.language_list(other), "Pascal")
        self.assertEqual(admin_obj.owner_username(other), self.su.username)
        fieldsets = admin_obj.get_fieldsets(self._admin_request(self.su))
        self.assertIn("programming_languages", fieldsets[0][1]["fields"])
        self.assertIn("editors", fieldsets[1][1]["fields"])

    def test_auto_translate_action_counts_and_messages(self):
        request = self._admin_request(self.su, method="post")
        with patch(
            "ai.services.auto_translate.translate_object",
            return_value={
                "prompt_name_en": "Common",
                "prompt_text_en": "skipped: same",
                "prompt_text_fr": "failed",
            },
        ):
            self._admin().auto_translate_selected(
                request, SharedPrompt.objects.filter(pk=self.shared.pk),
            )
        self.assertEqual(
            _message_texts(request),
            [("warning", "Переведено: 1, пропущено: 1, ошибок: 1")],
        )


class AIAppSettingsAdminExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.su = self.user_model.objects.create_superuser(
            username="appset-su", password="x", email="as@a.com",
        )

    def _admin(self):
        from ai.admin.models import AIAppSettingsAdmin
        from ai.admin.site import ai_admin_site
        return AIAppSettingsAdmin(AIAppSettings, ai_admin_site)

    def test_access_key_and_delete_always_denied(self):
        holder = self.user_model.objects.create_user(
            username="appset-key", password="x",
        )
        group = self._view_as_group(
            "appset-group", ["page.admin", "page.app_settings"],
        )
        group.users.add(holder)
        plain = self.user_model.objects.create_user(
            username="appset-plain", password="x",
        )
        admin_obj = self._admin()

        holder_request = self._admin_request(holder)
        self.assertTrue(admin_obj.has_module_permission(holder_request))
        self.assertTrue(admin_obj.has_view_permission(holder_request))
        self.assertTrue(admin_obj.has_change_permission(holder_request))
        self.assertFalse(admin_obj.has_delete_permission(holder_request))

        plain_request = self._admin_request(plain)
        self.assertFalse(admin_obj.has_module_permission(plain_request))
        self.assertFalse(admin_obj.has_view_permission(plain_request))
        self.assertFalse(admin_obj.has_change_permission(plain_request))
        self.assertFalse(admin_obj.has_add_permission(plain_request))
        self.assertFalse(admin_obj.has_delete_permission(plain_request))

        su_request = self._admin_request(self.su)
        self.assertFalse(admin_obj.has_delete_permission(su_request))

    def test_has_add_permission_only_when_no_singleton(self):
        admin_obj = self._admin()
        request = self._admin_request(self.su)
        AIAppSettings.get_solo()
        self.assertFalse(admin_obj.has_add_permission(request))
        AIAppSettings.objects.all().delete()
        self.assertTrue(admin_obj.has_add_permission(request))

    def test_changeform_add_skips_recent_rows(self):
        admin_obj = self._admin()
        request = self._admin_request(
            self.su, path="/ai/admin/ai/aiappsettings/add/",
        )
        AIAppSettings.objects.all().delete()
        with patch(
            "ai.admin.request_logs.build_recent_log_rows",
        ) as recent_logs, patch(
            "ai.admin.request_logs.build_recent_batch_rows",
        ) as recent_batches:
            admin_obj.changeform_view(request, object_id=None)
        recent_logs.assert_not_called()
        recent_batches.assert_not_called()


class ExternalDLAccountAdminExtraTests(AdminAccessBranchTests):
    def setUp(self):
        super().setUp()
        self.su = self.user_model.objects.create_superuser(
            username="ext-su", password="x", email="ext@a.com",
        )
        self.target = self.user_model.objects.create_user(
            username="ext-target", password="x",
        )

    def _admin(self):
        from ai.admin.models import ExternalDLAccountAdmin
        from ai.admin.site import ai_admin_site
        return ExternalDLAccountAdmin(ExternalDLAccount, ai_admin_site)

    def test_user_link_and_education_summary(self):
        admin_obj = self._admin()
        no_user = SimpleNamespace(user=None)
        self.assertEqual(admin_obj.user_link(no_user), "-")

        account = ExternalDLAccount.objects.create(
            user=self.target,
            external_user_id="9001",
            external_login="ext_login",
            education_form="очная",
            education_school_no="5",
            education_group_mask_id="ИТП-31",
            education_form_letter="А",
        )
        html = admin_obj.user_link(account)
        self.assertIn("ext-target", html)
        self.assertIn(
            reverse("admin:auth_user_change", args=[account.user_id]), html,
        )
        self.assertEqual(
            admin_obj.education_summary(account),
            "очная · 5 · ИТП-31 · А",
        )
        empty = SimpleNamespace(
            education_form="", education_school_no="",
            education_group_mask_id="", education_form_letter="",
        )
        self.assertEqual(admin_obj.education_summary(empty), "—")

    def test_get_form_removes_access_field_for_obj_without_user(self):
        admin_obj = self._admin()
        request = self._admin_request(self.su)
        orphan = ExternalDLAccount(
            external_user_id="9002", external_login="orphan",
        )
        form = admin_obj.get_form(request, obj=orphan)
        self.assertNotIn("user_ai_access_groups", form.base_fields)


class GuestAccessAccountAdminExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.su = self.user_model.objects.create_superuser(
            username="guest-su", password="x", email="g@a.com",
        )
        self.guest_user = self.user_model.objects.create_user(
            username="guest_abc", password="x",
        )
        self.profile = GuestAccessAccount.objects.create(
            user=self.guest_user,
            token_hash="a" * 64,
        )

    def _admin(self):
        from ai.admin.models import GuestAccessAccountAdmin
        from ai.admin.site import ai_admin_site
        return GuestAccessAccountAdmin(GuestAccessAccount, ai_admin_site)

    def test_add_permission_always_false(self):
        admin_obj = self._admin()
        self.assertFalse(
            admin_obj.has_add_permission(self._admin_request(self.su)),
        )

    def test_guest_user_and_blocked_display(self):
        admin_obj = self._admin()
        html = admin_obj.guest_user(self.profile)
        self.assertIn("guest_abc", html)
        self.assertIn(
            reverse("admin:auth_user_change", args=[self.guest_user.pk]), html,
        )
        self.assertFalse(admin_obj.blocked(self.profile))
        self.profile.blocked_at = SimpleNamespace()
        self.assertTrue(admin_obj.blocked(self.profile))

    def test_block_and_unblock_actions_update_counters_and_call_service(self):
        admin_obj = self._admin()
        qs = GuestAccessAccount.objects.filter(pk=self.profile.pk)

        block_request = self._admin_request(self.su, method="post")
        with patch("ai.services.guest_access.block_guest") as block:
            admin_obj.block_selected_guests(block_request, qs)
        block.assert_called_once()
        self.assertEqual(
            _message_texts(block_request),
            [("info", "Заблокировано гостей: 1")],
        )

        unblock_request = self._admin_request(self.su, method="post")
        with patch("ai.services.guest_access.unblock_guest") as unblock:
            admin_obj.unblock_selected_guests(unblock_request, qs)
        unblock.assert_called_once()
        self.assertEqual(
            _message_texts(unblock_request),
            [("info", "Разблокировано гостей: 1")],
        )


class UpdateLogAdminExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.su = get_user_model().objects.create_superuser(
            username="updextra-su", password="x", email="u@a.com",
        )

    def _admin(self):
        from ai.admin.models import UpdateLogAdmin
        from ai.admin.site import ai_admin_site
        return UpdateLogAdmin(UpdateLog, ai_admin_site)

    def test_short_description_empty_short_and_long(self):
        admin_obj = self._admin()
        self.assertEqual(
            admin_obj.short_description(SimpleNamespace(description="")), "",
        )
        self.assertEqual(
            admin_obj.short_description(SimpleNamespace(description="short")),
            "short",
        )
        long_text = "x" * 120
        self.assertEqual(
            admin_obj.short_description(SimpleNamespace(description=long_text)),
            "x" * 100 + "...",
        )


class DLEducationNameAdminExtraTests(TestCase):
    def test_school_title_fallback_and_missing_school(self):
        from ai.admin.models import DLEducationNameAdmin

        DLEducationName.objects.create(kind="school", key="S-1", title="ГГУ")
        group = DLEducationName.objects.create(
            kind="group", key="G-1", title="ИТП-31", school="S-1",
        )
        missing = DLEducationName.objects.create(
            kind="group", key="G-2", title="КЛ-9А", school="S-404",
        )
        admin_obj = DLEducationNameAdmin(DLEducationName, None)
        # Не из get_queryset (нет аннотации) — fallback-запрос.
        self.assertEqual(admin_obj.school_title(group), "ГГУ")
        self.assertEqual(admin_obj.school_title(missing), "S-404")


class RestrictedUserAdminExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.su = self.user_model.objects.create_superuser(
            username="user-su", password="x", email="r@a.com",
        )
        self.staff = self.user_model.objects.create_user(
            username="user-staff", password="x", is_staff=True,
        )
        self.plain = self.user_model.objects.create_user(
            username="user_plain", password="x",
        )

    def _admin(self):
        from ai.admin.models import RestrictedUserAdmin
        from ai.admin.site import ai_admin_site
        return RestrictedUserAdmin(self.user_model, ai_admin_site)

    def test_badges_and_dl_id(self):
        admin_obj = self._admin()
        self.assertEqual(admin_obj.is_staff_badge(self.su), "🟣")
        self.assertEqual(admin_obj.is_staff_badge(self.staff), "🔵")
        self.assertEqual(admin_obj.is_staff_badge(self.plain), "")
        self.assertEqual(admin_obj.dl_id(self.plain), "plain")
        self.assertEqual(admin_obj.dl_id(SimpleNamespace(username="user_42")), "42")
        self.assertEqual(admin_obj.dl_id(SimpleNamespace(username="")), "")

    def test_ai_access_groups_display(self):
        admin_obj = self._admin()
        self.assertEqual(admin_obj.ai_access_groups_display(self.plain), "—")
        group = self._view_as_group("display-group", ["page.admin"])
        group.users.add(self.plain)
        self.assertIn("display-group", admin_obj.ai_access_groups_display(self.plain))

    def test_readonly_includes_groups_display_for_non_editor(self):
        from ai.admin.models import RestrictedUserAdmin

        admin_obj = RestrictedUserAdmin(self.user_model, AdminSite())
        holder = self.user_model.objects.create_user(
            username="user-mgmt", password="x",
        )
        group = self._view_as_group(
            "user-mgmt-group", ["page.admin", "page.mgmt_users"],
        )
        group.users.add(holder)
        readonly = admin_obj.get_readonly_fields(
            self._admin_request(holder), self.plain,
        )
        self.assertIn("ai_access_groups_display", readonly)
        readonly_su = admin_obj.get_readonly_fields(
            self._admin_request(self.su), self.plain,
        )
        self.assertNotIn("ai_access_groups_display", readonly_su)


class TaskAdminExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.su = get_user_model().objects.create_superuser(
            username="task-su", password="x", email="tk@a.com",
        )
        self.task = Task.objects.create(
            node_id=7001, name="Задача", statement="Условие",
            file_extension=".pas",
        )

    def _admin(self):
        from ai.admin.models import TaskAdmin
        from ai.admin.site import ai_admin_site
        return TaskAdmin(Task, ai_admin_site)

    def test_get_readonly_fields_add_vs_change(self):
        admin_obj = self._admin()
        request = self._admin_request(self.su)
        self.assertNotIn("node_id", admin_obj.get_readonly_fields(request))
        self.assertIn(
            "node_id", admin_obj.get_readonly_fields(request, self.task),
        )

    def test_response_change_continue_addanother_and_no_query(self):
        admin_obj = self._admin()
        path = f"/ai/admin/ai/task/{self.task.pk}/change/"
        for field in ("_continue", "_addanother"):
            request = self._admin_request(
                self.su, method="post", path=path, data={field: "1"},
            )
            response = admin_obj.response_change(request, self.task)
            self.assertEqual(response.status_code, 302)
        request = self._admin_request(
            self.su, method="post", path=path, data={"_save": "1"},
        )
        response = admin_obj.response_change(request, self.task)
        self.assertEqual(response.status_code, 302)

    def test_refresh_from_dl_no_session_message(self):
        admin_obj = self._admin()
        request = self._admin_request(self.su, method="post")
        request.session["external_session_id"] = ""
        with patch("ai.admin.models.resolve_dl_session_id", return_value=""):
            admin_obj.refresh_from_dl(
                request, Task.objects.filter(pk=self.task.pk),
            )
        self.assertEqual(
            _message_texts(request),
            [("error", "Нет DLSID — обновление из DL невозможно.")],
        )

    def test_refresh_from_dl_success_and_error(self):
        from ai.integrations.dl_api_client import DLApiError

        other = Task.objects.create(node_id=7002, name="Old", statement="Old")
        admin_obj = self._admin()
        request = self._admin_request(self.su, method="post")
        request.session["external_session_id"] = "sid"

        def fake_fetch(node_id, session_id=None, remove_html_tags=False):
            if node_id == 7002:
                raise DLApiError("boom")
            return {"task_id": 88, "name": "New", "statement": "Stmt",
                    "path": "Root\\New"}

        def fake_apply(task, data):
            task.task_id = data["task_id"]
            task.name = data["name"]
            task.statement = data["statement"]
            task.tree_path = data["path"]

        with patch("ai.admin.models.fetch_task_info", side_effect=fake_fetch), \
                patch("ai.admin.models.apply_dl_task_info", side_effect=fake_apply):
            admin_obj.refresh_from_dl(
                request, Task.objects.filter(pk__in=[self.task.pk, other.pk]),
            )
        self.task.refresh_from_db()
        self.assertEqual(self.task.task_id, 88)
        self.assertEqual(self.task.name, "New")
        self.assertEqual(self.task.statement, "Stmt")
        self.assertEqual(self.task.tree_path, "Root\\New")
        texts = _message_texts(request)
        self.assertIn(("warning", "DL #7002: не удалось обновить (boom)."), texts)
        self.assertIn(("info", "Обновлено из DL: 1, ошибок: 1."), texts)


class TaskSolutionAdminExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.su = self.user_model.objects.create_superuser(
            username="sol-su-extra", password="x", email="sol@a.com",
        )
        self.staff = self.user_model.objects.create_user(
            username="sol-staff-extra", password="x", is_staff=True,
        )

    def _admin(self):
        from ai.admin.models import TaskSolutionAdmin
        from ai.admin.site import ai_admin_site
        return TaskSolutionAdmin(TaskSolution, ai_admin_site)

    def test_crud_permissions(self):
        admin_obj = self._admin()
        su_request = self._admin_request(self.su)
        staff_request = self._admin_request(self.staff)
        self.assertFalse(admin_obj.has_add_permission(su_request))
        self.assertFalse(admin_obj.has_change_permission(su_request))
        self.assertTrue(admin_obj.has_delete_permission(su_request))
        self.assertFalse(admin_obj.has_add_permission(staff_request))
        self.assertFalse(admin_obj.has_change_permission(staff_request))
        self.assertFalse(admin_obj.has_delete_permission(staff_request))

    def test_changelist_unknown_language_and_non_200_branch(self):
        TaskSolution.objects.create(
            task_node_id=9100, programming_language_id=9999,
            code="x", verdict=TaskSolution.VERDICT_PASSED,
            topic_name="", prompt_name="", external_user_id="",
        )
        admin_obj = self._admin()
        response = admin_obj.changelist_view(
            self._admin_request(self.su, path="/ai/admin/ai/tasksolution/"),
        )
        self.assertEqual(response.status_code, 200)
        row = response.context_data["sol_rows"][0]
        self.assertEqual(row["lang_name"], "9999")
        self.assertEqual(row["topic_name"], "—")
        self.assertEqual(row["prompt_name"], "—")
        self.assertEqual(row["user"], "—")
        self.assertEqual(row["log_url"], "")

        from django.http import HttpResponse
        from django.contrib.admin import ModelAdmin

        early = HttpResponse(status=302)
        with patch.object(
            ModelAdmin, "changelist_view", return_value=early,
        ):
            returned = admin_obj.changelist_view(
                self._admin_request(self.su, path="/ai/admin/ai/tasksolution/"),
            )
        self.assertIs(returned, early)
