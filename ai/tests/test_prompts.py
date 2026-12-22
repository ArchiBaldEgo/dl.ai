# Генерируемый тестовый модуль (выделен из бывшего ai/tests.py).
# Mock-атрибуты на request — штатная Django-идиома; глушим проверки pyright.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

from django.contrib.admin.sites import AdminSite
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, RequestFactory, TestCase
from pathlib import Path
import json
import time
from django.utils import timezone
from unittest.mock import patch
from ai.admin import PromptAdmin, PromptForm
from ai.core.i18n import get_localized_name, get_ui_language_suffix
from ai.models import AIAccessGroup, AIRequestLog, ArmPromptBinding, ProgrammingLanguage, Prompt, SharedPrompt, Task, Topic

from .helpers import (
    _AdminViewRequestMixin,
    make_prompt_developer,
)


class PromptFormTests(TestCase):
    def setUp(self):
        self.python_language = ProgrammingLanguage.objects.create(language_name="Python")
        self.c_language = ProgrammingLanguage.objects.create(language_name="C")
        self.python_topic = Topic.objects.create(
            topic_name_ru="Loops",
            programming_language=self.python_language,
        )
        self.c_topic = Topic.objects.create(
            topic_name_ru="Pointers",
            programming_language=self.c_language,
        )

    def test_form_sets_programming_language_from_prompt_topic(self):
        prompt = Prompt.objects.create(
            topic=self.python_topic,
            prompt_name_ru="Prompt",
            prompt_text_ru="Body",
        )

        form = PromptForm(instance=prompt)

        self.assertEqual(form.fields["programming_language"].initial, self.python_language.id)
        self.assertQuerySetEqual(
            form.fields["topic"].queryset,
            [self.python_topic],
            transform=lambda item: item,
        )

    def test_form_filters_topics_by_selected_language(self):
        # mode обязателен в форме с «Разделения промптов по режимам» (132a3ef):
        # без него form.is_valid() падает на 'This field is required.'
        form = PromptForm(
            data={
                "programming_language": str(self.python_language.id),
                "topic": str(self.python_topic.id),
                "prompt_name_ru": "Prompt",
                "prompt_text_ru": "Body",
                "mode": Prompt.MODE_SOLVE,
            }
        )

        self.assertTrue(form.is_valid())
        self.assertQuerySetEqual(
            form.fields["topic"].queryset,
            [self.python_topic],
            transform=lambda item: item,
        )

    def test_form_validates_topic_belongs_to_selected_language(self):
        form = PromptForm(
            data={
                "programming_language": str(self.python_language.id),
                "topic": str(self.c_topic.id),
                "prompt_name_ru": "Prompt",
                "prompt_text_ru": "Body",
            }
        )

        self.assertFalse(form.is_valid())
        self.assertIn("topic", form.errors)

class LocalizationHelpersTests(TestCase):
    def test_ui_language_suffix_mapping(self):
        self.assertEqual(get_ui_language_suffix("Русский"), "ru")
        self.assertEqual(get_ui_language_suffix("English"), "en")
        self.assertEqual(get_ui_language_suffix("Français"), "fr")
        self.assertEqual(get_ui_language_suffix("Russian"), "ru")

    def test_get_localized_name_falls_back(self):
        topic = Topic(topic_name_ru="Рус", topic_name_en="Eng", topic_name_fr="Fra")
        self.assertEqual(get_localized_name(topic, "Русский", "topic_name"), "Рус")
        self.assertEqual(get_localized_name(topic, "English", "topic_name"), "Eng")
        self.assertEqual(get_localized_name(topic, "Français", "topic_name"), "Fra")
        self.assertEqual(get_localized_name(topic, "Unknown", "topic_name"), "Рус")

    def test_get_localized_name_empty_fields_no_recursion(self):
        """Пустые *_ru поля НЕ роняют str() бесконечной рекурсией.

        __str__ Prompt/Topic/SharedPrompt делегируют в get_localized_name —
        старый фолбэк ``str(obj)`` зацикливался и давал RecursionError → 500
        на /admin/ai/prompt/add/ (log_addition) и на любом str() записи без
        имени (в т.ч. changelist). Фолбэк — безопасная подпись по pk.
        """
        # Без pk — подпись классом.
        self.assertEqual(get_localized_name(Prompt(), "", "prompt_name"), "Prompt")
        self.assertEqual(str(Prompt(prompt_name_ru="")), "Prompt")
        # С pk — «Класс #pk» (Prompt.__str__ имеет свой фолбэк «Prompt #id»,
        # но хелпер сам больше не рекурсирует для Topic/SharedPrompt).
        self.assertEqual(str(Prompt(prompt_name_ru="", pk=83)), "Prompt #83")
        self.assertEqual(str(Topic(topic_name_ru="", pk=5)), "Topic #5")
        shared = SharedPrompt(prompt_name_ru="", prompt_name_en="", prompt_name_fr="", pk=7)
        self.assertEqual(str(shared), "[Общий] SharedPrompt #7")
        # Сериализаторы поверх того же хелпера — тоже без рекурсии.
        from ai import serializers
        self.assertEqual(serializers.topic(Topic(pk=5), "Русский")["name"], "Topic #5")
        self.assertEqual(serializers.prompt(Prompt(pk=83), "Русский")["name"], "Prompt #83")

class PromptEffectiveTextTests(TestCase):
    def setUp(self):
        self.pl = ProgrammingLanguage.objects.create(language_name="Python")

    def test_effective_text_uses_ui_language(self):
        prompt = Prompt(
            prompt_name_ru="P",
            prompt_text_ru="Рус {language}",
            prompt_text_en="Eng {language}",
        )
        self.assertEqual(prompt.get_effective_text("Русский", "Python"), "Рус Python")
        self.assertEqual(prompt.get_effective_text("English", "Python"), "Eng Python")

    def test_shared_prompt_text_uses_ui_language(self):
        # Базовые поля удалены: цепочка локализации _en → _ru. Без _en английский
        # UI видит русский текст (fallback на _ru).
        shared = SharedPrompt(prompt_name_ru="S", prompt_text_ru="Рус {language}")
        prompt = Prompt(prompt_name_ru="P", shared_prompt=shared)
        self.assertEqual(prompt.get_effective_text("Русский", "C++"), "Рус C++")
        self.assertEqual(prompt.get_effective_text("English", "C++"), "Рус C++")

class PromptChangelistFilterTests(_AdminViewRequestMixin, TestCase):
    """Фильтры списка «Промпты»: язык/тема согласованы, «Мои» больше не
    уводит в редирект ``?e=1``, подписи владельца — ФИО/DL-id."""

    def setUp(self):
        self.factory = RequestFactory()
        from ai.models import ProgrammingLanguage, Topic

        self.su = get_user_model().objects.create_user(
            username="prompt-filter-su", password="x",
            is_superuser=True, is_staff=True,
        )
        self.alice = get_user_model().objects.create_user(
            username="alice", password="x",
            first_name="Алиса", last_name="Сидорова",
        )
        self.bob = get_user_model().objects.create_user(
            username="bob", password="x",
            first_name="Боб", last_name="Ким",
        )
        self.pascal = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.c_lang = ProgrammingLanguage.objects.create(language_name="C")
        self.topic_pascal = Topic.objects.create(
            topic_name_ru="Линейные", programming_language=self.pascal,
        )
        self.topic_c = Topic.objects.create(
            topic_name_ru="Линейные", programming_language=self.c_lang,
        )
        self.p_owned = Prompt.objects.create(
            prompt_name_ru="A", prompt_text_ru="t", mode="solve",
            topic=self.topic_pascal, owner=self.alice,
        )
        self.p_other = Prompt.objects.create(
            prompt_name_ru="B", prompt_text_ru="t", mode="solve",
            topic=self.topic_c, owner=self.bob,
        )
        self.p_no_topic = Prompt.objects.create(
            prompt_name_ru="C", prompt_text_ru="t", mode="find_error",
            programming_language=self.pascal, owner=self.alice,
        )
        self.p_shared = Prompt.objects.create(
            prompt_name_ru="D", prompt_text_ru="t", mode="solve",
            topic=self.topic_pascal, owner=self.bob,
        )
        self.p_shared.editors.add(self.alice)

    def _view(self, params=None, user=None):
        from ai.admin.models import PromptAdmin
        from ai.admin.site import ai_admin_site

        admin = PromptAdmin(Prompt, ai_admin_site)
        request = self._admin_request(
            user or self.su, path="/ai/admin/ai/prompt/", data=params or {},
        )
        return admin.changelist_view(request)

    def _names(self, response):
        return sorted(
            response.context_data["cl"].result_list.values_list(
                "prompt_name_ru", flat=True,
            )
        )

    def _filter(self, response, name):
        return next(
            spec for spec in response.context_data["cl"].filter_specs
            if type(spec).__name__ == name
        )

    def test_language_switch_drops_incompatible_topic(self):
        """Выбор языка снимает ?topic: тема другого языка давала пустой список."""
        response = self._view({
            "lang": str(self.pascal.pk), "topic": str(self.topic_c.pk),
        })
        self.assertEqual(response.status_code, 200)
        lang_filter = self._filter(response, "PromptLanguageFilter")
        choices = list(lang_filter.choices(response.context_data["cl"]))
        pascal = next(ch for ch in choices if ch["display"] == "Pascal")
        self.assertIn(f"lang={self.pascal.pk}", pascal["query_string"])
        self.assertNotIn("topic=", pascal["query_string"])

    def test_topic_choices_scoped_to_language_with_language_label(self):
        response = self._view({"lang": str(self.pascal.pk)})
        topic_filter = self._filter(response, "PromptTopicFilter")
        displays = [ch["display"] for ch in topic_filter.choices(
            response.context_data["cl"],
        )]
        self.assertIn("Pascal — Линейные", displays)
        self.assertNotIn("C — Линейные", displays)

    def test_topic_filter_and_no_topic_option(self):
        self.assertEqual(
            self._names(self._view({"topic": str(self.topic_pascal.pk)})),
            ["A", "D"],
        )
        self.assertEqual(
            self._names(self._view({"topic": "__none__"})), ["C"],
        )

    def test_legacy_topic_param_does_not_break(self):
        """Старая ссылка со стоковым topic__id__exact не уводит в ?e=1."""
        response = self._view({"topic__id__exact": str(self.topic_pascal.pk)})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self._names(response), ["A", "D"])

    def test_active_topic_always_listed_even_without_prompts(self):
        """Активное значение обязано быть среди опций: иначе браузер
        показывает первый пункт «Все», и фильтр выглядит сброшенным."""
        from ai.models import Topic

        empty = Topic.objects.create(
            topic_name_ru="Пустая", programming_language=self.pascal,
        )
        response = self._view({"topic": str(empty.pk)})
        topic_filter = self._filter(response, "PromptTopicFilter")
        values = [str(value) for value, _ in topic_filter.lookup_choices]
        self.assertIn(str(empty.pk), values)
        self.assertEqual(self._names(response), [])

    def test_active_topic_none_listed(self):
        response = self._view({"topic": "__none__"})
        topic_filter = self._filter(response, "PromptTopicFilter")
        values = [str(value) for value, _ in topic_filter.lookup_choices]
        self.assertIn("__none__", values)

    def test_search_request_keeps_active_filters(self):
        """?q=… вместе с языком/темой: ChangeList.params несёт фильтры
        (строковая форма поиска рендерит их скрытыми полями), выдача
        отфильтрована, а селекторы получили data-ai-filter-param для
        клиентской синхронизации."""
        response = self._view({
            "q": "A", "lang": str(self.pascal.pk),
            "topic": str(self.topic_pascal.pk),
        })
        cl = response.context_data["cl"]
        self.assertEqual(cl.params.get("lang"), str(self.pascal.pk))
        self.assertEqual(cl.params.get("topic"), str(self.topic_pascal.pk))
        self.assertEqual(self._names(response), ["A"])
        html = response.rendered_content
        self.assertIn('data-ai-filter-param="lang"', html)
        self.assertIn('data-ai-filter-param="topic"', html)

    def test_mine_filter_does_not_redirect(self):
        make_prompt_developer(self.alice)
        response = self._view({"mine": "1"}, user=self.alice)
        self.assertEqual(response.status_code, 200)
        # Владелец A/C + редактор D; чужой B не виден.
        self.assertEqual(self._names(response), ["A", "C", "D"])

    def test_owner_filter_labels_use_full_name_and_dl_id(self):
        response = self._view()
        user_filter = self._filter(response, "PromptUserIdFilter")
        labels = dict(user_filter.lookup_choices)
        self.assertEqual(labels[str(self.alice.pk)], "Алиса Сидорова (alice)")

    def test_owner_filter_includes_editor(self):
        response = self._view({"user_id": str(self.alice.pk)})
        self.assertEqual(self._names(response), ["A", "C", "D"])

    def test_search_by_owner_first_name(self):
        # Универсальный поиск видит и владельца, и редактора: Алиса — владелец
        # A/C и редактор D.
        self.assertEqual(self._names(self._view({"q": "Сидорова"})), ["A", "C", "D"])

class PromptEditorOwnerTests(_AdminViewRequestMixin, TestCase):
    """Поле «Доступ» промпта: владелец/редактор добавляет соредакторов сам,
    чужой промпт виден только на чтение, суперюзер — по-прежнему любой."""

    def setUp(self):
        self.factory = RequestFactory()
        from ai.admin.models import PromptAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import ProgrammingLanguage

        self.admin = PromptAdmin(Prompt, ai_admin_site)
        self.language = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.owner = get_user_model().objects.create_user(
            username="prompt-owner", password="x", first_name="Ольга",
        )
        make_prompt_developer(self.owner)
        self.editor = get_user_model().objects.create_user(
            username="prompt-editor", password="x", first_name="Егор",
        )
        make_prompt_developer(self.editor)
        self.outsider = get_user_model().objects.create_user(
            username="prompt-outsider", password="x", first_name="Ирина",
        )
        make_prompt_developer(self.outsider)
        self.plain = get_user_model().objects.create_user(
            username="prompt-plain", password="x",
        )
        self.prompt = Prompt.objects.create(
            prompt_name_ru="Свой", prompt_text_ru="t", mode="solve",
            programming_language=self.language, owner=self.owner,
        )

    def _request(self, user, method="get", path="/ai/admin/ai/prompt/", data=None):
        return self._admin_request(user, method=method, path=path, data=data)

    def test_owner_gets_editable_editors_and_readonly_owner(self):
        request = self._request(self.owner)
        self.assertEqual(
            self.admin.get_readonly_fields(request, self.prompt), ("owner",),
        )
        names = [name for name, _ in self.admin.get_fieldsets(request, self.prompt)]
        self.assertIn("Доступ", names)

    def test_outsider_gets_access_block_readonly(self):
        request = self._request(self.outsider)
        readonly = self.admin.get_readonly_fields(request, self.prompt)
        self.assertIn("owner", readonly)
        self.assertIn("editors", readonly)
        names = [name for name, _ in self.admin.get_fieldsets(request, self.prompt)]
        self.assertIn("Доступ", names)

    def test_add_form_has_no_access_block_for_non_superuser(self):
        request = self._request(self.owner)
        names = [name for name, _ in self.admin.get_fieldsets(request, None)]
        self.assertNotIn("Доступ", names)

    def test_editors_widget_uses_editor_search_endpoint(self):
        from ai.admin.models import PromptEditorAutocomplete

        request = self._request(self.owner)
        formfield = self.admin.formfield_for_manytomany(
            Prompt._meta.get_field("editors"), request,
        )
        self.assertIsInstance(formfield.widget, PromptEditorAutocomplete)
        self.assertIn("prompt/editor-search/", formfield.widget.get_url())

    def test_editor_search_returns_select2_json_for_prompt_dev(self):
        request = self._request(
            self.owner, path="/ai/admin/ai/prompt/editor-search/",
            data={"term": "Егор"},
        )
        response = self.admin.editor_search_view(request)
        self.assertEqual(response.status_code, 200)
        payload = json.loads(response.content)
        self.assertEqual(payload["results"][0]["id"], self.editor.pk)
        self.assertIn("Егор", payload["results"][0]["text"])

    def test_editor_search_denied_for_plain_user(self):
        request = self._request(
            self.plain, path="/ai/admin/ai/prompt/editor-search/",
            data={"term": "Егор"},
        )
        response = self.admin.editor_search_view(request)
        self.assertEqual(response.status_code, 403)

    def test_owner_saves_new_editor_through_change_form(self):
        request = self._request(
            self.owner, method="post",
            path=f"/ai/admin/ai/prompt/{self.prompt.pk}/change/",
            data={
                "mode": "solve",
                "programming_language": str(self.language.pk),
                "topic": "",
                "shared_prompt": "",
                "prompt_name_ru": "Свой",
                "prompt_name_en": "",
                "prompt_name_fr": "",
                "prompt_text_ru": "t",
                "prompt_text_en": "",
                "prompt_text_fr": "",
                "prompt_text_override": "",
                "editors": [str(self.editor.pk)],
                "_save": "Сохранить",
            },
        )
        response = self.admin.changeform_view(request, object_id=str(self.prompt.pk))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(self.prompt.editors.filter(pk=self.editor.pk).exists())

class PromptBulkAddEditorActionTests(_AdminViewRequestMixin, TestCase):
    """Массовая выдача права редактирования: «Добавить редактора…» из списка
    промптов (суперюзер, промежуточная форма с autocomplete)."""

    def setUp(self):
        self.factory = RequestFactory()
        from ai.admin.models import PromptAdmin
        from ai.admin.site import ai_admin_site

        self.admin = PromptAdmin(Prompt, ai_admin_site)
        self.su = get_user_model().objects.create_user(
            username="editor-su", password="x",
            is_superuser=True, is_staff=True,
        )
        self.alice = get_user_model().objects.create_user(
            username="editor-alice", password="x", first_name="Алиса",
        )
        self.bob = get_user_model().objects.create_user(
            username="editor-bob", password="x", first_name="Боб",
        )
        self.p1 = Prompt.objects.create(
            prompt_name_ru="One", prompt_text_ru="t", owner=self.alice,
        )
        self.p2 = Prompt.objects.create(
            prompt_name_ru="Two", prompt_text_ru="t", owner=self.bob,
        )

    def _post(self, data, user=None):
        return self._admin_request(
            user or self.su, method="post",
            path="/ai/admin/ai/prompt/", data=data,
        )

    def _action_request(self, extra=None):
        from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME

        data = {
            "action": ["add_editor"],
            ACTION_CHECKBOX_NAME: [str(self.p1.pk), str(self.p2.pk)],
            "index": ["0"],
        }
        data.update(extra or {})
        return self._post(data)

    def _action_queryset(self):
        return Prompt.objects.filter(pk__in=[self.p1.pk, self.p2.pk])

    def test_first_call_renders_intermediate_form(self):
        request = self._action_request()
        response = self.admin.add_editor(request, self._action_queryset())
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.template_name, "admin/ai/prompt_add_editor.html")
        self.assertEqual(response.context_data["prompt_count"], 2)
        self.assertContains(response, 'name="action" value="add_editor"')

    def test_second_call_adds_editor_skipping_owner(self):
        request = self._action_request({"editor": [str(self.alice.pk)]})
        response = self.admin.add_editor(request, self._action_queryset())
        self.assertEqual(response.status_code, 302)
        # A — её промпт (владелец, пропуск), B — чужой (добавлена редактором).
        self.assertNotIn(self.alice, self.p1.editors.all())
        self.assertIn(self.alice, self.p2.editors.all())
        request = self._action_request({"editor": [str(self.bob.pk)]})
        self.admin.add_editor(request, self._action_queryset())
        self.assertIn(self.bob, self.p1.editors.all())
        self.assertNotIn(self.bob, self.p2.editors.all())

    def test_invalid_editor_rerenders_form_with_errors(self):
        request = self._action_request({"editor": ["999999"]})
        response = self.admin.add_editor(request, self._action_queryset())
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context_data["form"].errors)

    def test_only_superuser_can_use_action(self):
        request = self._post({}, user=self.alice)
        self.assertFalse(self.admin.has_add_editor_permission(request))
        self.assertNotIn("add_editor", self.admin.get_actions(request))
        self.assertTrue(self.admin.has_add_editor_permission(self._post({})))

class PromptOwnProgrammingLanguageTests(TestCase):
    """Собственный FK-язык промпта (миграция 0048): выбор языка в админке —
    настоящий селект, значение СОХРАНЯЕТСЯ (раньше поле было виртуальным и
    язык существовал только через тему), промпт без темы работает «на весь
    язык» и попадает в фронтовые сериализаторы."""

    def setUp(self):
        self.python_language = ProgrammingLanguage.objects.create(language_name="Python")
        self.c_language = ProgrammingLanguage.objects.create(language_name="C")
        self.python_topic = Topic.objects.create(
            topic_name_ru="Loops", programming_language=self.python_language,
        )

    def _form_data(self, **overrides):
        data = {
            "prompt_name_ru": "Prompt",
            "prompt_text_ru": "Body",
            "mode": Prompt.MODE_SOLVE,
            "programming_language": str(self.python_language.id),
 "topic": "",
        }
        data.update(overrides)
        return data

    def test_save_prompt_with_language_and_no_topic(self):
        from ai.admin.forms import PromptForm
        form = PromptForm(data=self._form_data())
        self.assertTrue(form.is_valid(), form.errors)
        prompt = form.save()
        self.assertEqual(prompt.programming_language_id, self.python_language.id)
        self.assertIsNone(prompt.topic_id)

    def test_edit_language_persists(self):
        from ai.admin.forms import PromptForm
        prompt = Prompt.objects.create(
            prompt_name_ru="Prompt", prompt_text_ru="Body",
            programming_language=self.python_language, mode=Prompt.MODE_SOLVE,
        )
        form = PromptForm(data=self._form_data(programming_language=str(self.c_language.id)), instance=prompt)
        self.assertTrue(form.is_valid(), form.errors)
        saved = form.save()
        saved.refresh_from_db()
        self.assertEqual(saved.programming_language_id, self.c_language.id)

    def test_form_initial_uses_own_language_when_no_topic(self):
        from ai.admin.forms import PromptForm
        prompt = Prompt.objects.create(
            prompt_name_ru="Prompt", prompt_text_ru="Body",
            programming_language=self.c_language, mode=Prompt.MODE_SOLVE,
        )
        form = PromptForm(instance=prompt)
        self.assertEqual(form.fields["programming_language"].initial, self.c_language.id)

    def test_serializer_exposes_own_language(self):
        from ai.views import serialize_prompt
        prompt = Prompt.objects.create(
            prompt_name_ru="Prompt", prompt_text_ru="Body",
            programming_language=self.python_language, mode=Prompt.MODE_SOLVE,
        )
        data = serialize_prompt(prompt, "Русский")
        self.assertEqual(data["programming_language_id"], self.python_language.id)

class PromptDefaultsAccessTests(_AdminViewRequestMixin, TestCase):
    """«Промпты по умолчанию» (/ai/admin/prompt-defaults/) открыты супер-
    юзеру и любому допущенному в админку (page.prompt_defaults — baseline,
    ТЗ 2026-10-19); юзер без допуска (не staff, без page.admin) — 403;
    в гостевом режиме пункт навигации скрыт."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _get(self, user):
        from unittest.mock import patch
        from ai.admin.prompt_defaults import admin_prompt_defaults_view
        request = self._admin_request(user, path="/ai/admin/prompt-defaults/")
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="12345",
        ):
            return admin_prompt_defaults_view(request)

    def test_superuser_allowed(self):
        su = self.user_model.objects.create_user(
            username="pd-super", password="x", is_superuser=True, is_staff=True,
        )
        response = self._get(su)
        self.assertEqual(response.status_code, 200)

    def test_prompt_developer_allowed(self):
        dev = self.user_model.objects.create_user(username="pd-dev", password="x")
        make_prompt_developer(dev)
        response = self._get(dev)
        self.assertEqual(response.status_code, 200)

    def test_plain_staff_forbidden(self):
        """Staff с допуском в админку — 200 (baseline); юзер вовсе без
        допуска (не staff, нет page.admin) — 403."""
        staff = self.user_model.objects.create_user(
            username="pd-staff", password="x", is_staff=True,
        )
        response = self._get(staff)
        self.assertEqual(response.status_code, 200)

        outsider = self.user_model.objects.create_user(
            username="pd-outsider", password="x",
        )
        response = self._get(outsider)
        self.assertEqual(response.status_code, 403)

    def _nav_tools(self, user, view_as_group=None):
        from unittest.mock import patch
        from ai.admin.site import ai_admin_site
        request = self._admin_request(user, path="/ai/admin/")
        if view_as_group is not None:
            self._enter_view_as(request, view_as_group)
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="12345",
        ):
            ctx = ai_admin_site.each_context(request)
        return {
            m["object_name"]
            for app in ctx["available_apps"]
            if app["app_label"].startswith("ai-tools")
            for m in app["models"]
        }

    def test_prompt_defaults_nav_for_developer(self):
        dev = self.user_model.objects.create_user(username="pd-nav", password="x")
        make_prompt_developer(dev)
        self.assertIn("AiArmPromptDefaults", self._nav_tools(dev))

    def test_prompt_defaults_nav_honest_in_view_as(self):
        """baseline: у группы с page.admin «Промпты по умолчанию» остаются
        видны; без page.admin честные ключи пусты — пункт скрыт."""
        su = self.user_model.objects.create_user(
            username="pd-nav-viewas", password="x", is_superuser=True, is_staff=True,
        )
        self.assertIn("AiArmPromptDefaults", self._nav_tools(su))
        with_admin = self._view_as_group("Эмуля-with-admin", ["page.admin"])
        self.assertIn(
            "AiArmPromptDefaults",
            self._nav_tools(su, view_as_group=with_admin),
            "page.prompt_defaults — baseline, page.admin сохраняет его в эмуляции",
        )
        bare = self._view_as_group("Эмуля-bare-nav", [])
        self.assertNotIn(
            "AiArmPromptDefaults",
            self._nav_tools(su, view_as_group=bare),
        )

    def test_test_data_nav_stays_without_context_flag(self):
        """Генератор тестовых записей живёт ТОЛЬКО в меню «Тестовые данные»;
        флаг show_test_data_link для журнала удалён вместе с кнопкой
        «Добавить запись» (контекст больше его не несёт)."""
        su = self.user_model.objects.create_user(
            username="td-link", password="x", is_superuser=True, is_staff=True,
        )
        from unittest.mock import patch
        from ai.admin.site import ai_admin_site
        request = self._admin_request(su, path="/ai/admin/")
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="12345",
        ):
            ctx = ai_admin_site.each_context(request)
        self.assertNotIn("show_test_data_link", ctx)
        self.assertIn("AiTestData", self._nav_tools(su))
        bare = self._view_as_group("Эмуля-bare-td", [])
        self.assertNotIn("AiTestData", self._nav_tools(su, view_as_group=bare))

class PromptTranslateTabsArityTests(SimpleTestCase):
    """translateField(targetKey, sourceText) зовётся РОВНО двумя
    аргументами (target, текст-источник). Раньше вызов шёл тремя
    (kind, key, source.text): «kind» попадал в targetKey → сервер получал
    target="name"/"text" и всегда отвечал 400 «Неизвестный целевой язык»
    — автоперевод RU→EN/FR никогда не срабатывал."""

    def _source(self):
        from pathlib import Path
        path = (
            Path(__file__).resolve().parent.parent.parent
            / "static" / "admin" / "js" / "prompt_translate_tabs.js"
        )
        return path.read_text(encoding="utf-8")

    def test_translate_field_called_with_two_args(self):
        src = self._source()
        self.assertIn("translateField(key, source.text)", src)
        self.assertNotIn("translateField(kind, key", src)

    def test_batch_results_template_renders_dl_link_and_interim_note(self):
        """Карточка результата: r.dl_url → ссылка в DL (escapeHtml НЕ нужен —
        link.textContent); в renderReport есть ветка плашки interim.

        Логика карточки вынесена в отдельный JS-файл
        (static/admin/ai/batch_results/index.js), а шаблон — чистый
        контейнер (общий partial у четырёх страниц)."""
        from pathlib import Path
        path = (
            Path(__file__).resolve().parent.parent.parent / "static" / "admin" / "ai"
            / "batch_results" / "index.js"
        )
        src = path.read_text(encoding="utf-8")
        self.assertIn("r.dl_url", src)
        self.assertIn("link.textContent", src)
        self.assertNotIn("innerHTML = r.", src)  # сырой контент модели не пробрасывается
        self.assertIn("setInterimNote", src)
        self.assertIn("report.interim", src)

class PromptDebugSanitizeTests(SimpleTestCase):
    """sanitize_addition: от ответа модели остаётся только текст дополнения."""

    def test_strips_fences_label_and_whitespace(self):
        from ai.services.prompt_debug import sanitize_addition

        text = "```\nТЕКСТ ДОПОЛНЕНИЯ:\nПроверяй   граничные\nслучаи.\n```"
        self.assertEqual(sanitize_addition(text), "Проверяй граничные случаи.")

    def test_short_or_empty_returns_blank(self):
        from ai.services.prompt_debug import sanitize_addition

        self.assertEqual(sanitize_addition(""), "")
        self.assertEqual(sanitize_addition("ок"), "")

class PromptDebugMessageTests(SimpleTestCase):
    """build_debug_message: модели-редактору уходит ошибка DL и данные теста.

    Требование пользователя: при отладке промтов модель получает и сообщение
    DL, и входные/эталонные данные проваленного теста. Раньше эти блоки не
    покрывались тестами — состав задания мог молча разъехаться с DL REST API.
    """

    @staticmethod
    def _message(**overrides):
        from ai.services.prompt_debug import build_debug_message

        params = {
            "current_prompt": "Реши задачу на Ассемблере.",
            "task_statement": "Посчитайте y по формуле",
            "code": "org 100h\nmov ax, 1",
            "dl_comment": "[test1]: Тест не прошел: y sgn[2]: -20.",
            "raw_response": "Вот решение: ...",
            "test_data": [{
                "test_number": 1,
                "input": "a sgn: 30\nb sgn[2]: 50",
                "expected_output": "y sgn[2]: -20",
            }],
        }
        params.update(overrides)
        return build_debug_message(**params)

    def test_includes_dl_comment_and_test_data(self):
        message = self._message()
        self.assertIn("КОММЕНТАРИЙ DL (ОШИБКА)", message)
        self.assertIn("Тест не прошел: y sgn[2]: -20.", message)
        self.assertIn("ДАННЫЕ ПРОВАЛЕННОГО ТЕСТА", message)
        self.assertIn("Тест 1", message)
        self.assertIn("a sgn: 30", message)
        self.assertIn("b sgn[2]: 50", message)
        self.assertIn("y sgn[2]: -20", message)

    def test_test_data_section_omitted_without_data(self):
        message = self._message(test_data=[], dl_comment="")
        self.assertNotIn("ДАННЫЕ ПРОВАЛЕННОГО ТЕСТА", message)
        self.assertNotIn("КОММЕНТАРИЙ DL (ОШИБКА)", message)
        # Задание всё равно просит текст дополнения.
        self.assertIn("Верни ТОЛЬКО текст дополнения", message)

    def test_test_data_kept_when_budget_tight(self):
        """Тест-данные приоритетнее кода/ответа: длинный промпт их не вытесняет."""
        message = self._message(current_prompt="Правило. " * 600)
        self.assertIn("a sgn: 30", message)
        self.assertIn("y sgn[2]: -20", message)

class PromptDebugCommitTests(TestCase):
    """commit_prompt_additions: куда пишется правка и как она накапливается."""

    def setUp(self):
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Линейные", programming_language=self.lang,
        )
        self.owner = get_user_model().objects.create_user(
            username="pd_owner", password="x", is_staff=True,
        )
        self.stranger = get_user_model().objects.create_user(
            username="pd_stranger", password="x", is_staff=True,
        )

    def test_appends_to_prompt_text_ru_with_single_heading(self):
        from ai.services.prompt_debug import PROMPT_DEBUG_HEADER, commit_prompt_additions

        prompt = Prompt.objects.create(
            prompt_name_ru="P", prompt_text_ru="Реши задачу.", owner=self.owner,
            programming_language=self.lang, topic=self.topic,
        )
        ok, error, info = commit_prompt_additions(
            prompt.pk, ["Проверяй формат вывода."], user=self.owner,
        )
        self.assertTrue(ok, error)
        self.assertEqual(info["target_field"], "prompt_text_ru")
        prompt.refresh_from_db()
        self.assertEqual(
            prompt.prompt_text_ru,
            "Реши задачу.\n\n" + PROMPT_DEBUG_HEADER + "\n- Проверяй формат вывода.",
        )
        # Повторное дополнение — без второй шапки и без дубля.
        ok, _error, info2 = commit_prompt_additions(
            prompt.pk, ["Проверяй формат вывода."], user=self.owner,
        )
        self.assertTrue(ok)
        self.assertEqual(info2["appended"], [])
        self.assertEqual(info2["already_present"], ["Проверяй формат вывода."])
        prompt.refresh_from_db()
        self.assertEqual(prompt.prompt_text_ru.count(PROMPT_DEBUG_HEADER), 1)
        self.assertEqual(prompt.prompt_text_ru.count("- Проверяй формат вывода."), 1)

    def test_override_takes_priority_and_ru_stays_untouched(self):
        from ai.services.prompt_debug import commit_prompt_additions

        prompt = Prompt.objects.create(
            prompt_name_ru="P", prompt_text_ru="Старый RU.",
            prompt_text_override="Override base.", owner=self.owner,
            programming_language=self.lang,
        )
        ok, _error, info = commit_prompt_additions(
            prompt.pk, ["Учитывай пустой ввод."], user=self.owner,
        )
        self.assertTrue(ok)
        prompt.refresh_from_db()
        self.assertEqual(info["target_field"], "prompt_text_override")
        self.assertTrue(prompt.prompt_text_override.startswith("Override base."))
        self.assertIn("Учитывай пустой ввод.", prompt.prompt_text_override)
        self.assertEqual(prompt.prompt_text_ru, "Старый RU.")

    def test_shared_prompt_materializes_raw_text_without_placeholders(self):
        """Первый коммит в shared-промпт: override = СЫРОЙ текст (плейсхолдеры
        не подставлены), сам общий промпт не изменён."""
        from ai.services.prompt_debug import commit_prompt_additions

        shared = SharedPrompt.objects.create(
            prompt_name_ru="Общий",
            prompt_text_ru="Реши {message} на {language}, тема {topic}.",
        )
        prompt = Prompt.objects.create(
            prompt_name_ru="P",
            shared_prompt=shared,
            owner=self.owner,
            programming_language=self.lang,
        )
        ok, _error, info = commit_prompt_additions(
            prompt.pk, ["Проверяй корректность ввода."], user=self.owner,
        )
        self.assertTrue(ok)
        prompt.refresh_from_db()
        shared.refresh_from_db()
        self.assertEqual(info["target_field"], "prompt_text_override")
        self.assertIsNotNone(prompt.prompt_text_override)
        self.assertIn("{message}", prompt.prompt_text_override)
        self.assertIn("{language}", prompt.prompt_text_override)
        self.assertIn("Проверяй корректность ввода.", prompt.prompt_text_override)
        self.assertEqual(
            shared.prompt_text_ru, "Реши {message} на {language}, тема {topic}.",
        )

    def test_prompt_without_shared_prompt_commits_under_lock(self):
        """Регресс: ``select_for_update`` + ``select_related("shared_prompt")``.

        ``shared_prompt`` — nullable FK, и Postgres отвечал «FOR UPDATE cannot be
        applied to the nullable side of an outer join» на КАЖДЫЙ коммит в
        обычный промпт (без общего предка) — правки из отладки не сохранялись
        вовсе. Блокировка берётся только на строку Prompt.
        """
        from ai.services.prompt_debug import commit_prompt_additions

        prompt = Prompt.objects.create(
            prompt_name_ru="Обычный", prompt_text_ru="Реши задачу.",
            owner=self.owner, programming_language=self.lang, topic=self.topic,
        )
        self.assertIsNone(prompt.shared_prompt_id)
        ok, error, info = commit_prompt_additions(
            prompt.pk, ["Проверяй формат вывода."], user=self.owner,
        )
        self.assertTrue(ok, error)
        self.assertEqual(info["target_field"], "prompt_text_ru")

    def test_foreign_prompt_without_rights_is_rejected(self):
        from ai.services.prompt_debug import commit_prompt_additions

        prompt = Prompt.objects.create(
            prompt_name_ru="P", prompt_text_ru="База.", owner=self.owner,
            programming_language=self.lang,
        )
        ok, error, _info = commit_prompt_additions(
            prompt.pk, ["Проверяй корректность ввода."], user=self.stranger,
        )
        self.assertFalse(ok)
        self.assertIn("Нет прав", error)
        prompt.refresh_from_db()
        self.assertEqual(prompt.prompt_text_ru, "База.")

    def test_editor_membership_allows_commit(self):
        from ai.services.prompt_debug import commit_prompt_additions

        prompt = Prompt.objects.create(
            prompt_name_ru="P", prompt_text_ru="База.", owner=self.owner,
            programming_language=self.lang,
        )
        prompt.editors.add(self.stranger)
        ok, error, _info = commit_prompt_additions(
            prompt.pk, ["Проверяй корректность ввода."], user=self.stranger,
        )
        self.assertTrue(ok, error)

class CanEditPromptTests(TestCase):
    """Единый владелец правил правки промпта (страница и фоновый раннер)."""

    def setUp(self):
        from ai.admin.permissions import add_user_to_builtin_ai_group
        from ai.core.constants import BUILTIN_GROUP_PROMPT_DEV

        self.owner = get_user_model().objects.create_user(
            username="acl_owner", password="x", is_staff=True,
        )
        self.stranger = get_user_model().objects.create_user(
            username="acl_stranger", password="x", is_staff=True,
        )
        self.prompt_developer = get_user_model().objects.create_user(
            username="acl_pd", password="x",
        )
        add_user_to_builtin_ai_group(self.prompt_developer, BUILTIN_GROUP_PROMPT_DEV)
        self.prompt = Prompt.objects.create(
            prompt_name_ru="P", prompt_text_ru="t", owner=self.owner,
        )

    def test_rules(self):
        from ai.admin.permissions import can_edit_prompt

        self.assertTrue(can_edit_prompt(self.owner, self.prompt))
        self.assertFalse(can_edit_prompt(self.stranger, self.prompt))
        # Разработчик промптов — чужое не правит (только участник/владелец).
        self.assertFalse(can_edit_prompt(self.prompt_developer, self.prompt))
        # Суперюзер — любые промпты.
        superuser = get_user_model().objects.create_superuser(
            username="acl_super", password="x", email="s@x.io",
        )
        self.assertTrue(can_edit_prompt(superuser, self.prompt))
        # Ключ «перезаписывать чужие».
        from ai.models import AIAccessGroup, AIAdminGroupPermission

        group = AIAccessGroup.objects.create(name="Редакторы ACL")
        perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.prompt_admin.edit_others",
            defaults={"label": "x", "section": "page"},
        )
        group.permissions.add(perm)
        group.users.add(self.stranger)
        self.assertTrue(can_edit_prompt(self.stranger, self.prompt))
        # PromptAdmin делегирует в тот же хелпер.
        from ai.admin import PromptAdmin
        from django.contrib.admin.sites import AdminSite

        admin = PromptAdmin(Prompt, AdminSite())
        request = RequestFactory().get("/")
        request.user = self.prompt_developer
        self.assertFalse(admin._can_edit_prompt(request, self.prompt))

class PromptDebugRunnerTests(TestCase):
    """Полный путь пары «Отладка промтов» через воркер (модели/DL замоканы)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="pd_runner", password="x", is_staff=True,
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Линейные", programming_language=self.lang,
        )
        self.task = Task.objects.create(
            node_id=7301, task_id=8301, name="A", statement="Сложите a и b",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.prompt = Prompt.objects.create(
            prompt_name_ru="Промпт отладки",
            prompt_text_ru="Реши задачу на Pascal.",
            owner=self.user,
            programming_language=self.lang,
            topic=self.topic,
        )

    # ── helpers ────────────────────────────────────────────────────────────
    class _Model:
        """Модель: код на решение + «редактор», распознаваемый по заданию."""

        def __init__(self):
            self.solve_calls = 0
            self.editor_calls = 0
            # Все полученные задания (строка) — тесты проверяют, что редактору
            # ушли ошибка DL и данные проваленного теста.
            self.messages = []

        async def handler(self, messages, conv_id):
            text = messages if isinstance(messages, str) else str(messages)
            self.messages.append(text)
            if "Верни ТОЛЬКО текст дополнения" in text:
                self.editor_calls += 1
                return (f"Проверяй граничные случаи, вариант {self.editor_calls}.", 5)
            self.solve_calls += 1
            return ("program a; begin writeln(1); end.", 10)

    @staticmethod
    def _dl(verdicts):
        """DL-мок: verdicts по номеру вызова (последний повторяется)."""
        calls = {"n": 0}

        def dl(session_id, node_id, code, ext, **kwargs):
            verdict = verdicts[min(calls["n"], len(verdicts) - 1)]
            calls["n"] += 1
            if verdict == "solved":
                return {
                    "verdict": "solved", "comment": "Все тесты успешно пройдены",
                    "submit_error": "", "queue_id": 1, "code_sent": code,
                }
            return {
                "verdict": "failed", "comment": "Тест 1: неверный ответ",
                "submit_error": "", "queue_id": 1, "code_sent": code,
            }

        return dl, calls

    def _seed_job(self, run_id, total_pairs=1):
        import time as _t
        from ai.runners import arm_runner

        now_ts = _t.time()
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "prompt_debug", "status": "running",
            "error_message": "", "total_models": 1, "total_pairs": total_pairs,
            "completed_pairs": 0, "completed_models": 0,
            "current_model_key": "", "current_model_title": "",
            "current_task_node_id": "", "current_task_name": "",
            "results": [], "report": None,
            "created_at_ts": now_ts, "updated_at_ts": now_ts,
        }

    def _run(self, run_id, model, dl_mock, *, prompt_attempts, prompt_id="__own__",
             node_ids=None, test_data=None):
        """Прогнать воркер; живой job остаётся в self._job после воркера."""
        from ai.runners import arm_runner

        node_ids = list(node_ids or [self.task.node_id])
        self._seed_job(run_id, total_pairs=len(node_ids))
        try:
            with (
                patch("ai.runners.arm_runner._test_solution_on_dl", dl_mock),
                patch(
                    "ai.runners.arm_runner.fetch_failed_test_data",
                    return_value=list(test_data or []),
                ),
            ):
                arm_runner._run_batch_job_worker(
                    run_id, node_ids,
                    [{"key": "FakeModel", "title": "FakeModel", "handler": model.handler}],
                    self.user.id, "DLSID-1",
                    ui_language="Русский", dl_test=True,
                    prompt_id=(
                        self.prompt.pk if prompt_id == "__own__" else prompt_id
                    ),
                    course_id=1450,
                    programming_language_id=self.lang.id,
                    programming_language_name=self.lang.language_name,
                    topic_id=self.topic.id,
                    topic_name=self.topic.topic_name_ru,
                    run_type="prompt_debug",
                    prompt_attempts=prompt_attempts,
                )
                self._job = arm_runner._jobs.get(run_id) or {}
        finally:
            arm_runner._jobs.pop(run_id, None)
        from ai.models import AIModelTestRun

        return AIModelTestRun.objects.get(run_id=run_id)

    # ── tests ──────────────────────────────────────────────────────────────
    def test_fail_then_solve_commits_only_effective_addition(self):
        """Два провала → успех: в промпт идёт ТОЛЬКО последняя правка.

        Регресс по реальному прогону: 4 попытки давали один и тот же вердикт DL,
        решилась только 5-я — а в промпт попадали все четыре пересказа одного
        правила. Дополнение сохраняется, только если именно после него пара
        прошла; несработавшие остаются в payload (UI: «на результат не
        повлияло»), но не в общем промпте.
        """
        from ai.services.prompt_debug import PROMPT_DEBUG_HEADER

        run_id = "d" * 32
        model = self._Model()
        dl_mock, dl_calls = self._dl(["failed", "failed", "solved", "solved"])
        run = self._run(run_id, model, dl_mock, prompt_attempts=3)

        self.assertEqual(run.run_type, "prompt_debug")
        self.assertEqual(run.status, "completed")
        row = run.results.get()
        payload = row.prompt_debug
        self.assertEqual(len(payload["attempts"]), 3)
        self.assertTrue(payload["committed"])
        self.assertEqual(payload["attempts"][0]["verdict"], "failed")
        # Первая правка не изменила вердикт → не сохранена, но помечена как
        # «не повлияло» (а не «пара не решена»).
        self.assertFalse(payload["attempts"][0]["applied"])
        self.assertTrue(payload["attempts"][0]["ineffective"])
        # Вторая — при ней пара решилась.
        self.assertTrue(payload["attempts"][1]["applied"])
        self.assertFalse(payload["attempts"][1].get("ineffective"))
        self.assertEqual(payload["attempts"][2]["verdict"], "solved")
        self.assertEqual(payload["attempts"][2]["addition"], "")
        # Проверочный проход: решено итоговым (сокращённым) промптом.
        self.assertEqual(payload["verification"]["verdict"], "solved")
        self.assertGreaterEqual(dl_calls["n"], 4)

        self.prompt.refresh_from_db()
        self.assertIn(PROMPT_DEBUG_HEADER, self.prompt.prompt_text_ru)
        self.assertNotIn("вариант 1.", self.prompt.prompt_text_ru)
        self.assertIn("вариант 2.", self.prompt.prompt_text_ru)
        self.assertEqual(self.prompt.prompt_text_ru.count(PROMPT_DEBUG_HEADER), 1)

        log = AIRequestLog.objects.get(message=f"Prompt debug run {run_id}")
        self.assertEqual(log.mode, AIRequestLog.MODE_PROMPT_DEBUG)
        self.assertEqual(log.batch_run_id, run_id)
        # Сводка прогона: промпт дополнен, правки по парам, проверка.
        report = run.report or {}
        self.assertEqual(report["prompt_debug"]["prompts_updated"], 1)
        self.assertEqual(report["prompt_debug"]["committed_pairs"], 1)
        self.assertEqual(report["prompt_debug"]["verification"]["checked"], 1)
        self.assertEqual(report["prompt_debug"]["verification"]["solved"], 1)
        # «Исправлено»: сначала не прошло, после правки промпта прошло.
        self.assertEqual(report["prompt_debug"]["fixed"], 1)
        fixed_topics = report["prompt_debug"]["fixed_by_topic"]
        self.assertEqual(len(fixed_topics), 1)
        self.assertEqual(fixed_topics[0]["topic"], self.topic.topic_name_ru)
        self.assertEqual(fixed_topics[0]["count"], 1)
        self.assertEqual(fixed_topics[0]["items"][0]["attempts"], 3)
        # Те же цифры — в разрезе модели/темы (колонка «Исправлено»).
        self.assertEqual(report["per_model"][0]["fixed"], 1)
        self.assertEqual(report["per_topic"][0]["fixed"], 1)

        # Лёгкий снапшот (страница/поллинг, job уже нет — из БД): цифры
        # берутся из сохранённого отчёта, а не пересчитываются по строкам
        # без payload'ов (иначе «Сводка» показывала бы нули).
        from ai.runners import arm_runner

        snapshot = arm_runner.get_arm_run_snapshot(run_id, light_results=True)
        light_stats = snapshot["report"]["prompt_debug"]
        self.assertEqual(light_stats["prompts_updated"], 1)
        self.assertEqual(light_stats["committed_pairs"], 1)
        self.assertEqual(light_stats["fixed"], 1)
        self.assertEqual(light_stats["verification"]["solved"], 1)
        light_row = snapshot["results"][0]
        self.assertTrue(light_row["prompt_debug_state"]["fixed"])
        self.assertTrue(light_row["prompt_debug_state"]["committed"])

    def test_editor_gets_dl_comment_and_failed_test_data(self):
        """Редактор промпта получает сообщение DL и вход/эталон проваленного теста.

        Требование пользователя: при отладке промтов модель видит не только
        код и промпт, но и то, что именно сказал DL и на каких данных пара
        упала (DL REST API get-failed-tests + get-test-data).
        """
        run_id = "e" * 32
        model = self._Model()
        dl_mock, _calls = self._dl(["failed", "failed"])
        test_data = [{
            "test_number": 1,
            "input": "a sgn: 30\nb sgn[2]: 50",
            "expected_output": "y sgn[2]: -20",
            "input_truncated": False,
            "expected_truncated": False,
        }]
        run = self._run(
            run_id, model, dl_mock, prompt_attempts=2, test_data=test_data,
        )

        editor_messages = [
            text for text in model.messages
            if "Верни ТОЛЬКО текст дополнения" in text
        ]
        self.assertEqual(len(editor_messages), 1)
        message = editor_messages[0]
        self.assertIn("Тест 1: неверный ответ", message)
        self.assertIn("a sgn: 30", message)
        self.assertIn("b sgn[2]: 50", message)
        self.assertIn("y sgn[2]: -20", message)
        # Данные теста сохраняются в строке пары (карточка результата).
        row = run.results.get()
        self.assertEqual(row.dl_test_data, json.dumps(test_data, ensure_ascii=False))
        # И в КАЖДОЙ попытке + в проверке: в карточке видно вход/эталон
        # ровно того теста, на котором пара упала в этой попытке.
        payload = row.prompt_debug
        self.assertEqual(len(payload["attempts"]), 2)
        for attempt in payload["attempts"]:
            self.assertEqual(attempt["test_data"], test_data)
        self.assertEqual(payload["verification"]["verdict"], "failed")
        self.assertEqual(payload["verification"]["test_data"], test_data)

    def test_first_try_solve_is_not_fixed(self):
        """Пара, решённая с первой попытки, — НЕ «исправленная» правкой."""
        run_id = "9" * 32
        model = self._Model()
        dl_mock, _calls = self._dl(["solved", "solved"])
        run = self._run(run_id, model, dl_mock, prompt_attempts=3)

        payload = run.results.get().prompt_debug
        self.assertEqual(len(payload["attempts"]), 1)
        self.assertFalse(payload["committed"])
        stats = (run.report or {}).get("prompt_debug") or {}
        self.assertEqual(stats.get("fixed"), 0)
        self.assertEqual(stats.get("fixed_by_topic"), [])
        # Нет исправлений — нет и колонки: счётчик в разрезах не появляется.
        self.assertNotIn("fixed", run.report["per_model"][0])

    def test_legacy_saved_report_without_fixed_stats_renders(self):
        """Сохранённый отчёт СТАРОГО прогона (до статистики «исправлено») не
        имеет части ключей — страница не падает KeyError'ом, счётчики
        достраиваются нулями."""
        from ai.runners import arm_runner

        report = {"hints": []}
        arm_runner._attach_prompt_debug_report(
            report, [], stats={
                "prompts_updated": 1,
                "committed_pairs": 1,
                "skipped_pairs": 0,
                "verification": {"checked": 1, "solved": 1},
            },
        )
        stats = report["prompt_debug"]
        self.assertEqual(stats["fixed"], 0)
        self.assertEqual(stats["fixed_by_topic"], [])
        self.assertEqual(stats["verification"]["failed"], 0)
        self.assertEqual(stats["verification"]["regressed"], 0)
        self.assertFalse(any("Исправлено" in h for h in report["hints"]))

    def test_exhausted_attempts_do_not_commit(self):
        """Пара так и не решена — промпт не изменён, правки только в payload."""
        run_id = "e" * 32
        model = self._Model()
        dl_mock, _calls = self._dl(["failed"])
        run = self._run(run_id, model, dl_mock, prompt_attempts=2)

        row = run.results.get()
        payload = row.prompt_debug
        self.assertEqual(len(payload["attempts"]), 2)
        self.assertFalse(payload["committed"])
        self.assertIn("не сохранены", payload["commit_error"])
        self.assertTrue(payload["attempts"][0]["addition"])
        self.assertFalse(payload["attempts"][0]["applied"])
        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.prompt_text_ru, "Реши задачу на Pascal.")
        self.assertEqual(model.editor_calls, 1)

    def test_attempt_limit_one_makes_no_edits(self):
        run_id = "f" * 32
        model = self._Model()
        dl_mock, _calls = self._dl(["failed"])
        run = self._run(run_id, model, dl_mock, prompt_attempts=1)

        payload = run.results.get().prompt_debug
        self.assertEqual(len(payload["attempts"]), 1)
        self.assertFalse(payload["committed"])
        self.assertEqual(model.editor_calls, 0)
        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.prompt_text_ru, "Реши задачу на Pascal.")

    def test_no_rights_skips_pair_without_model_call(self):
        other = get_user_model().objects.create_user(
            username="pd_other_owner", password="x", is_staff=True,
        )
        self.prompt.owner = other
        self.prompt.save(update_fields=["owner"])
        self.user.is_staff = False
        self.user.save(update_fields=["is_staff"])

        run_id = "a" * 32
        model = self._Model()
        dl_mock, dl_calls = self._dl(["solved"])
        run = self._run(run_id, model, dl_mock, prompt_attempts=2)

        row = run.results.get()
        self.assertEqual(row.verdict, "skipped")
        self.assertEqual(row.failure_reason, "skipped")
        self.assertTrue(row.prompt_debug["skipped"])
        self.assertIn("нет прав", row.prompt_debug["skip_reason"])
        self.assertEqual(model.solve_calls, 0)
        self.assertEqual(model.editor_calls, 0)
        self.assertEqual(dl_calls["n"], 0)
        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.prompt_text_ru, "Реши задачу на Pascal.")

    def test_verification_rerun_reads_final_prompt(self):
        """Проверка идёт по УЖЕ дополненному промпту и пишет свой вердикт."""
        from ai.runners import arm_runner
        from ai.services.prompt_debug import PROMPT_DEBUG_HEADER

        seen_messages = []

        class _CapturingModel(self._Model):
            async def handler(self, messages, conv_id):
                seen_messages.append(messages)
                return await super().handler(messages, conv_id)

        run_id = "b" * 32
        model = _CapturingModel()
        dl_mock, _calls = self._dl(["failed", "solved", "solved"])
        run = self._run(run_id, model, dl_mock, prompt_attempts=2)

        payload = run.results.get().prompt_debug
        self.assertTrue(payload["committed"])
        self.assertEqual(payload["verification"]["verdict"], "solved")
        # Последний вызов модели — проверочный: в сообщении уже есть дополнение.
        self.assertIn(PROMPT_DEBUG_HEADER, seen_messages[-1])
        self.assertIn("вариант 1.", seen_messages[-1])
        # usage пары суммирует попытки, редактора и проверку (токены моделей).
        self.assertGreater(payload["usage"]["tokens"], 0)

    def test_prompt_debug_creates_no_solve_message_snapshot(self):
        """«Отладка промтов» не фиксирует сообщение пары на старте.

        Снимок и кэш-порядок — только у batch: здесь основной проход шлёт
        override, а проверка обязана собрать сообщение заново из свежего
        промпта в БД (иначе правки редактора не учитывались бы).
        """
        from ai.runners import arm_runner

        real_prepare = arm_runner._prepare_batch_run
        contexts = []

        def spy_prepare(*args, **kwargs):
            ctx = real_prepare(*args, **kwargs)
            contexts.append(ctx)
            return ctx

        model = self._Model()
        dl_mock, _calls = self._dl(["failed", "solved", "solved"])
        with patch("ai.runners.arm_runner._prepare_batch_run", side_effect=spy_prepare):
            self._run("c" * 32, model, dl_mock, prompt_attempts=1)

        self.assertEqual(len(contexts), 1)
        ctx = contexts[0]
        self.assertFalse(
            any("solve_message" in tc for tc in ctx["task_ctxs"]),
        )
        self.assertIs(ctx["execution_ctxs"], ctx["task_ctxs"])

    def test_default_binding_keeps_edits_across_runs(self):
        """Промпт «по привязке» правится в ТОЙ ЖЕ строке и остаётся действующим.

        Второй прогон по той же привязке видит уже дополненный текст, правки
        не дублируются, сама привязка и номер промпта не меняются.
        """
        from ai.models import ArmPromptBinding
        from ai.services.prompt_debug import PROMPT_DEBUG_HEADER

        binding = ArmPromptBinding.objects.create(
            programming_language=self.lang, topic=self.topic,
            mode=ArmPromptBinding.MODE_SOLVE, prompt=self.prompt,
        )
        # Прогон 1: провал → правка → успех.
        model1 = self._Model()
        dl1, _calls1 = self._dl(["failed", "solved", "solved"])
        self._run("1" * 32, model1, dl1, prompt_attempts=2, prompt_id=None)

        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.prompt_text_ru.count(PROMPT_DEBUG_HEADER), 1)
        self.assertIn("вариант 1.", self.prompt.prompt_text_ru)

        # Прогон 2: та же привязка, пара решается сразу — редактор не зовётся,
        # сообщение уже содержит накопленное дополнение.
        seen = []

        class _CapturingModel(self._Model):
            async def handler(self, messages, conv_id):
                seen.append(messages)
                return await super().handler(messages, conv_id)

        model2 = _CapturingModel()
        dl2, _calls2 = self._dl(["solved", "solved"])
        self._run("2" * 32, model2, dl2, prompt_attempts=2, prompt_id=None)

        self.assertEqual(model2.editor_calls, 0)
        self.assertIn(PROMPT_DEBUG_HEADER, seen[0])
        self.assertIn("вариант 1.", seen[0])
        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.prompt_text_ru.count(PROMPT_DEBUG_HEADER), 1)
        self.assertEqual(self.prompt.prompt_text_ru.count("вариант 1."), 1)
        binding.refresh_from_db()
        self.assertEqual(binding.prompt_id, self.prompt.pk)

    # ── сбой редактора / безлимитные попытки / живые попытки ───────────────
    def test_editor_failure_closes_pair_and_keeps_model_loop(self):
        """Сбой редактора закрывает ПАРУ (payload с попытками), а не цикл модели.

        Регрессия: исключение провайдера в вызове редактора раньше уносило
        весь цикл модели — оставшиеся задачи не решались, а у пары не было
        payload'а (в UI оставался только вердикт проверки).
        """
        second = Task.objects.create(
            node_id=7304, task_id=8304, name="B", statement="x",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )

        class _EditorBoomModel(self._Model):
            async def handler(self, messages, conv_id):
                text = messages if isinstance(messages, str) else str(messages)
                if "Верни ТОЛЬКО текст дополнения" in text:
                    self.editor_calls += 1
                    raise RuntimeError("пул ботов недоступен")
                self.solve_calls += 1
                return ("program a; begin writeln(1); end.", 10)

        run_id = "4" * 32
        model = _EditorBoomModel()
        dl_mock, _calls = self._dl(["failed"])
        run = self._run(
            run_id, model, dl_mock, prompt_attempts=2,
            node_ids=[self.task.node_id, second.node_id],
        )

        self.assertEqual(run.status, "completed")
        rows = list(run.results.all())
        # Обе задачи модели отработаны — цикл модели не упал.
        self.assertEqual(len(rows), 2)
        for row in rows:
            payload = row.prompt_debug or {}
            self.assertEqual(len(payload.get("attempts") or []), 1)
            self.assertIn("Редактор промпта не ответил", payload.get("stopped") or "")
            self.assertFalse(payload.get("committed"))
        self.assertGreaterEqual(model.editor_calls, 2)
        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.prompt_text_ru, "Реши задачу на Pascal.")

    def test_pair_close_crash_does_not_kill_model_loop(self):
        """Сбой ЗАКРЫТИЯ пары (коммит/запись payload) не обрывает цикл модели.

        Регрессия: ``_finish_prompt_debug_pair`` вызывался ВНЕ try — его
        исключение уносило весь цикл модели, оставшиеся пары попадали только
        в проверку («основной проход по паре не выполнялся»), а промпт для них
        не правился.
        """
        from ai.runners import arm_runner

        second = Task.objects.create(
            node_id=7305, task_id=8305, name="B", statement="x",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        run_id = "7" * 32
        model = self._Model()
        dl_mock, _calls = self._dl(["solved"])
        real_finish = arm_runner._finish_prompt_debug_pair
        calls = {"n": 0}

        def flaky_finish(ctx, task_ctx, model_, payload, state):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("БД недоступна")
            return real_finish(ctx, task_ctx, model_, payload, state)

        with patch("ai.runners.arm_runner._finish_prompt_debug_pair", side_effect=flaky_finish):
            run = self._run(
                run_id, model, dl_mock, prompt_attempts=2,
                node_ids=[self.task.node_id, second.node_id],
            )

        self.assertEqual(run.status, "completed")
        rows = {row.task.node_id: row for row in run.results.select_related("task")}
        self.assertEqual(set(rows), {self.task.node_id, second.node_id})
        for node_id, row in rows.items():
            payload = row.prompt_debug or {}
            # Основной проход был у ОБЕИХ пар — проверка не пишет «не выполнялся».
            self.assertEqual(payload.get("note") or "", "", node_id)
            self.assertEqual(len(payload.get("attempts") or []), 1, node_id)
        # Сбой пары не должен оставлять вечную строку «выполняется…».
        live = [r for r in (self._job.get("results") or []) if r.get("_live")]
        self.assertEqual(live, [])
        self.assertEqual(self._job.get("completed_pairs"), 2)

    def test_commit_retry_saves_addition_after_transient_error(self):
        """Транзиентный сбой БД при коммите не теряет успешную правку промпта."""
        from ai.services import prompt_debug as pd

        run_id = "8" * 32
        model = self._Model()
        dl_mock, _calls = self._dl(["failed", "solved", "solved"])
        real_commit = pd.commit_prompt_additions
        calls = {"n": 0}

        def flaky_commit(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("deadlock detected")
            return real_commit(*args, **kwargs)

        with patch("ai.services.prompt_debug.commit_prompt_additions",
                   side_effect=flaky_commit):
            run = self._run(run_id, model, dl_mock, prompt_attempts=3)

        self.prompt.refresh_from_db()
        self.assertIn("вариант 1.", self.prompt.prompt_text_ru)
        payload = run.results.get().prompt_debug or {}
        self.assertTrue(payload.get("committed"))
        self.assertEqual(calls["n"], 2)

    def test_commit_failure_reports_human_readable_error(self):
        """Сбой коммита: в карточке — человеческая фраза, а не текст СУБД.

        Регресс по жалобе на «Не удалось сохранить промпт: Не удалось сохранить
        правки промпта: FOR UPDATE cannot be applied…» — двойной префикс и
        сырой SQL ничего не говорят пользователю; техническая причина остаётся
        в логе прогона (logger.exception в retry-обёртке).
        """
        run_id = "9" * 32
        model = self._Model()
        dl_mock, _calls = self._dl(["failed", "solved", "solved"])

        with patch("ai.services.prompt_debug.commit_prompt_additions",
                   side_effect=RuntimeError(
                       "FOR UPDATE cannot be applied to the nullable side "
                       "of an outer join")):
            run = self._run(run_id, model, dl_mock, prompt_attempts=3)

        payload = run.results.get().prompt_debug or {}
        error = payload.get("commit_error") or ""
        self.assertTrue(error, "ошибка коммита должна быть в payload")
        self.assertNotIn("FOR UPDATE", error)
        self.assertNotIn("Не удалось сохранить промпт:", error)
        self.assertIn("Правки не записаны", error)
        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.prompt_text_ru, "Реши задачу на Pascal.")

    def test_zero_attempts_loops_until_skip_button(self):
        """Попыток = 0 → цикл без ограничения; метка «Далее» закрывает пару."""
        from ai.runners import arm_runner

        run_id = "5" * 32
        node_id = self.task.node_id

        class _SkipOnFirstSolveModel(self._Model):
            async def handler(self, messages, conv_id):
                text = messages if isinstance(messages, str) else str(messages)
                if "Верни ТОЛЬКО текст дополнения" in text:
                    self.editor_calls += 1
                    return ("Проверяй граничные случаи подробнее.", 5)
                self.solve_calls += 1
                # Пользователь нажал «Далее», пока шла первая попытка.
                arm_runner._jobs[run_id].setdefault("skipped_pairs", set()).add(
                    ("FakeModel", node_id)
                )
                return ("program a; begin writeln(1); end.", 10)

        model = _SkipOnFirstSolveModel()
        dl_mock, dl_calls = self._dl(["failed"])
        run = self._run(run_id, model, dl_mock, prompt_attempts=0)

        payload = run.results.get().prompt_debug
        # Без «Далее» цикл был бы бесконечным: DL всегда проваливает.
        self.assertEqual(len(payload["attempts"]), 1)
        self.assertTrue(payload["stopped_by_user"])
        self.assertIn("Далее", payload["stopped"])
        self.assertEqual(payload["max_attempts"], 0)
        self.assertEqual(model.editor_calls, 0)
        self.assertEqual(dl_calls["n"], 2)  # попытка + проверочный проход
        self.prompt.refresh_from_db()
        self.assertEqual(self.prompt.prompt_text_ru, "Реши задачу на Pascal.")

    def test_failed_attempt_visible_in_live_results(self):
        """Первая неудача публикуется в живых результатах до конца пары."""
        from ai.runners import arm_runner

        run_id = "6" * 32
        observed = []

        class _InspectingModel(self._Model):
            async def handler(self, messages, conv_id):
                text = messages if isinstance(messages, str) else str(messages)
                if "Верни ТОЛЬКО текст дополнения" in text:
                    self.editor_calls += 1
                    return ("Проверяй граничные случаи подробнее.", 5)
                self.solve_calls += 1
                if self.solve_calls == 2:
                    # Вторая попытка: пара уже должна быть видна в job.
                    observed.extend(
                        dict(row) for row in arm_runner._jobs[run_id].get("results") or []
                    )
                return ("program a; begin writeln(1); end.", 10)

        model = _InspectingModel()
        dl_mock, _calls = self._dl(["failed", "solved", "solved"])
        run = self._run(run_id, model, dl_mock, prompt_attempts=2)
        job = self._job

        self.assertEqual(len(observed), 1)
        self.assertTrue(observed[0]["_live"])
        self.assertEqual(observed[0]["verdict"], "failed")
        self.assertEqual(len(observed[0]["prompt_debug"]["attempts"]), 1)
        # Итоговая пара ЗАМЕНИЛА живую, а не задвоила её.
        self.assertEqual(len(job["results"]), 1)
        self.assertFalse(job["results"][0].get("_live"))
        self.assertEqual(job["completed_pairs"], 1)
        self.assertEqual(run.results.count(), 1)

    def test_pair_row_visible_from_the_first_model_call(self):
        """Строка пары видна в результатах с самого старта («выполняется…»).

        Раньше строка появлялась только по завершении пары: первые минуты
        прогона «Ответы моделей» были пусты, а после перезагрузки страницы
        пустой список читался как «результаты пропали». Сводка при этом тоже
        не исчезает — «в работе N».
        """
        from ai.runners import arm_runner

        run_id = "4" * 32
        probe = self._Model()
        seen = {}

        async def handler(messages, conv_id):
            if "results" not in seen:
                job = arm_runner._jobs.get(run_id) or {}
                seen["results"] = [dict(row) for row in (job.get("results") or [])]
                seen["report"] = arm_runner._interim_live_report(job)
            return await probe.handler(messages, conv_id)

        model = type("ProbeModel", (), {"handler": staticmethod(handler)})()
        dl_mock, _calls = self._dl(["failed", "solved", "solved"])
        _run = self._run(run_id, model, dl_mock, prompt_attempts=2)

        live = seen["results"]
        self.assertEqual(len(live), 1)
        self.assertTrue(live[0]["_live"])
        self.assertEqual(live[0]["status"], "running")
        self.assertEqual(live[0]["verdict"], "")
        self.assertIsNone(live[0]["result_id"])
        # Сводка живого прогона существует (раньше была None → карточка скрыта).
        self.assertIsNotNone(seen["report"])
        self.assertEqual(seen["report"]["running"], 1)
        self.assertEqual(seen["report"]["total_pairs"], 0)
        self.assertTrue(seen["report"]["interim"])

        # После завершения пары заглушка заменена итоговой строкой — без дублей.
        job = self._job
        self.assertEqual(len(job["results"]), 1)
        self.assertFalse(job["results"][0].get("_live"))
        self.assertEqual(job["results"][0]["verdict"], "solved")
        self.assertEqual(job["completed_pairs"], 1)

    def test_request_skip_marks_only_current_prompt_debug_pairs(self):
        from ai.runners import arm_runner

        run_id = "7" * 32
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "run_type": "prompt_debug", "status": "running",
            "model_progress": [
                {"model_key": "M1", "current_task_node_id": "7301"},
                {"model_key": "M2", "current_task_node_id": ""},
            ],
        }
        batch_id = "8" * 32
        arm_runner._jobs[batch_id] = {
            "run_id": batch_id, "run_type": "batch", "status": "running",
            "model_progress": [{"model_key": "M1", "current_task_node_id": "7301"}],
        }
        try:
            self.assertEqual(arm_runner.request_prompt_debug_skip(run_id), 1)
            self.assertTrue(
                arm_runner._is_pair_skip_requested(run_id, "M1", "7301")
            )
            # Повторное нажатие ничего нового не помечает.
            self.assertEqual(arm_runner.request_prompt_debug_skip(run_id), 0)
            # Обычный пакетный прогон «Далее» не поддерживает.
            self.assertEqual(arm_runner.request_prompt_debug_skip(batch_id), 0)
        finally:
            arm_runner._jobs.pop(run_id, None)
            arm_runner._jobs.pop(batch_id, None)

    def test_task_without_prompt_is_skipped(self):
        """Нет привязки и нет ручного промпта → пара пропущена, модель не зовётся."""
        task = Task.objects.create(
            node_id=7302, task_id=8302, name="B", statement="x",
            topic=None, programming_language=None, file_extension=".pas",
        )
        model = self._Model()
        dl_mock, dl_calls = self._dl(["solved"])
        self._seed_job("3" * 32)
        from ai.runners import arm_runner

        try:
            with (
                patch("ai.runners.arm_runner._test_solution_on_dl", dl_mock),
                patch("ai.runners.arm_runner.fetch_failed_test_data", return_value=[]),
            ):
                arm_runner._run_batch_job_worker(
                    "3" * 32, [task.node_id],
                    [{"key": "FakeModel", "title": "FakeModel", "handler": model.handler}],
                    self.user.id, "DLSID-1",
                    ui_language="Русский", dl_test=True,
                    prompt_id=None, course_id=1450,
                    programming_language_id=self.lang.id,
                    programming_language_name=self.lang.language_name,
                    run_type="prompt_debug", prompt_attempts=2,
                )
        finally:
            arm_runner._jobs.pop("3" * 32, None)

        from ai.models import AIModelTestRun

        row = AIModelTestRun.objects.get(run_id="3" * 32).results.get()
        self.assertEqual(row.verdict, "skipped")
        self.assertTrue(row.prompt_debug["skipped"])
        self.assertIn("промпта", row.prompt_debug["skip_reason"])
        self.assertEqual(model.solve_calls, 0)
        self.assertEqual(dl_calls["n"], 0)

class PromptDebugAdminViewTests(_AdminViewRequestMixin, TestCase):
    """Страница /arm/prompt-debug/ и её старт: режим, попытки, права."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(
            username="pd_admin", password="x", is_staff=True,
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Линейные", programming_language=self.lang,
        )
        self.prompt = Prompt.objects.create(
            prompt_name_ru="Свой промпт", prompt_text_ru="Реши.",
            owner=self.user, programming_language=self.lang, topic=self.topic,
        )

    def _page(self):
        from ai.admin.arm import admin_arm_prompt_debug_view

        request = self._admin_request(
            self.user, path="/ai/admin/arm/prompt-debug/",
        )
        with (
            patch("ai.admin.arm._resolve_active_course_id", return_value=(1450, "")),
            patch("ai.admin.arm._fetch_delta_options", return_value=[]),
            patch("ai.admin.arm.get_arm_solve_model_options", return_value=[]),
        ):
            response = admin_arm_prompt_debug_view(request)
        return response, response.render().content.decode()

    def _start(self, payload):
        from ai.admin.arm import admin_arm_prompt_debug_start_view

        request = self._admin_request(
            self.user, method="post", path="/ai/admin/arm/prompt-debug/start/",
            data=json.dumps(payload), content_type="application/json",
        )
        request.session["external_session_id"] = "DLSID-TEST"
        return admin_arm_prompt_debug_start_view(request)

    def test_page_renders_debug_mode(self):
        _response, html = self._page()
        self.assertIn("ARM: Отладка промтов", html)
        self.assertIn('name="prompt_attempts"', html)
        self.assertIn("/ai/admin/arm/prompt-debug/start/", html)
        self.assertIn('id="arm-solve-mode"', html)
        self.assertNotIn('id="armSaveSolutions"', html)
        # Фильтр промптов по языку: у опций есть language_id.
        self.assertIn('"language_id": %d' % self.lang.id, html)
        # Язык — единственный single-select; опция несёт id, расширение и имя
        # (data-ext/data-name), чтобы JS красил дерево и подставлял темы/промпты
        # без запросов к DL.
        self.assertIn('id="armLanguageSelect"', html)
        self.assertIn(
            '<option value="%d" data-ext=".pas" data-name="Pascal">Pascal</option>'
            % self.lang.id,
            html,
        )

    def test_start_passes_run_type_and_attempts(self):
        calls = {}

        def fake_start(*args, **kwargs):
            calls["kwargs"] = kwargs
            return "run-1", ""

        with (
            patch("ai.admin.arm.start_batch_solve_run", side_effect=fake_start),
            patch("ai.admin.arm.get_arm_run_snapshot", return_value={"run_id": "run-1"}),
        ):
            response = self._start({
                "node_ids": [7301],
                "models": ["FakeModel"],
                "language_id": self.lang.id,
                "course_id": 1450,
                "prompt_id": self.prompt.pk,
                "prompt_attempts": "",
                "record_stats": True,
                "save_solutions": True,
            })
        self.assertEqual(response.status_code, 200)
        body = json.loads(response.content)
        self.assertTrue(body["ok"])
        self.assertEqual(calls["kwargs"]["run_type"], "prompt_debug")
        # Пустое поле попыток → дефолт 5.
        self.assertEqual(calls["kwargs"]["prompt_attempts"], 5)
        # Статистика и кэш решений для отладки принудительно выключены.
        self.assertFalse(calls["kwargs"]["record_stats"])
        self.assertFalse(calls["kwargs"]["save_solutions"])

    def test_start_rejects_invalid_attempts(self):
        # 0 — НЕ ошибка: «без ограничения» (остановка кнопкой «Далее»).
        for value in (11, "abc", -1):
            response = self._start({
                "node_ids": [7301],
                "models": ["FakeModel"],
                "language_id": self.lang.id,
                "course_id": 1450,
                "prompt_id": self.prompt.pk,
                "prompt_attempts": value,
            })
            self.assertEqual(response.status_code, 400, value)
            self.assertIn(
                "Попыток на пару", json.loads(response.content)["message"],
            )

    def test_start_accepts_zero_attempts_as_unlimited(self):
        calls = {}

        def fake_start(*args, **kwargs):
            calls["kwargs"] = kwargs
            return "run-1", ""

        with (
            patch("ai.admin.arm.start_batch_solve_run", side_effect=fake_start),
            patch("ai.admin.arm.get_arm_run_snapshot", return_value={"run_id": "run-1"}),
        ):
            response = self._start({
                "node_ids": [7301],
                "models": ["FakeModel"],
                "language_id": self.lang.id,
                "course_id": 1450,
                "prompt_id": self.prompt.pk,
                "prompt_attempts": 0,
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(calls["kwargs"]["prompt_attempts"], 0)

    def test_start_rejects_foreign_prompt_without_rights(self):
        other = get_user_model().objects.create_user(
            username="pd_admin_other", password="x", is_staff=True,
        )
        foreign = Prompt.objects.create(
            prompt_name_ru="Чужой", prompt_text_ru="x", owner=other,
            programming_language=self.lang,
        )
        response = self._start({
            "node_ids": [7301],
            "models": ["FakeModel"],
            "language_id": self.lang.id,
            "course_id": 1450,
            "prompt_id": foreign.pk,
            "prompt_attempts": 3,
        })
        self.assertEqual(response.status_code, 400)
        self.assertIn("Нет прав", json.loads(response.content)["message"])

class PromptDebugJournalTests(TestCase):
    """Журнал и лёгкие снапшоты: режим prompt_debug виден и не теряется."""

    def setUp(self):
        from ai.models import AIModelTestRun

        self.user = get_user_model().objects.create_user(
            username="pd_journal", password="x",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Линейные", programming_language=self.lang,
        )
        self.task = Task.objects.create(
            node_id=7401, task_id=8401, name="A", statement="x",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.run_id = "c" * 32
        self.run = AIModelTestRun.objects.create(
            run_id=self.run_id,
            run_type=AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
            status=AIModelTestRun.STATUS_COMPLETED,
            course_id=1450,
        )
        from ai.models import AIModelTestResult

        self.result = AIModelTestResult.objects.create(
            run=self.run, task=self.task,
            model_key="FakeModel", model_title="FakeModel",
            status="ok", verdict="solved",
            duration_seconds=1.0, tokens=10,
            short_response="r", raw_response="raw", code="code",
            dl_comment="c", dl_queue_id=1,
            file_extension_snapshot=".pas",
            topic_name_snapshot="Линейные", prog_lang_snapshot="Pascal",
            prompt_debug={
                "prompt_id": 1, "prompt_name": "P", "max_attempts": 3,
                "attempts": [
                    {"attempt": 1, "verdict": "failed", "dl_comment": "x",
                     "addition": "Проверяй корректность ввода.", "applied": True},
                ],
                "committed": True, "commit_error": "",
                "usage": {"duration": 1.0, "tokens": 10, "prompt_tokens": 0},
                "verification": {"verdict": "solved", "dl_comment": "ok"},
                "skipped": False, "skip_reason": "",
            },
        )
        self.log = AIRequestLog.objects.create(
            user=self.user, source="arm", mode=AIRequestLog.MODE_PROMPT_DEBUG,
            message=f"Prompt debug run {self.run_id}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
            batch_run_id=self.run_id,
        )

    def test_is_batch_solve_log_covers_prompt_debug(self):
        from ai.admin.request_logs import _is_batch_solve_log

        self.assertTrue(_is_batch_solve_log(self.log))

    def test_row_contexts_carry_run_type(self):
        from ai.admin.request_logs import _batch_log_row_contexts

        ctx = _batch_log_row_contexts([self.log])[self.log.pk]
        self.assertEqual(ctx["run_type"], "prompt_debug")

    def test_snapshot_and_light_results(self):
        from ai.admin.request_logs import _build_batch_log_snapshot

        snapshot = _build_batch_log_snapshot(self.log)
        self.assertEqual(snapshot["run_type"], "prompt_debug")
        self.assertEqual(snapshot["results"][0]["has_prompt_debug"], True)
        self.assertEqual(
            snapshot["results"][0]["prompt_debug_state"]["verification"], "solved",
        )
        self.assertNotIn("prompt_debug", snapshot["results"][0])

    def test_list_user_runs_page_url(self):
        from ai.runners import arm_runner

        run_id = "d" * 32
        arm_runner._jobs[run_id] = {
            "run_id": run_id, "user_id": self.user.id, "run_type": "prompt_debug",
            "status": "running", "completed_pairs": 0, "total_pairs": 1,
            "run_name": "pd", "current_task_name": "",
            "created_at_ts": time.time(), "updated_at_ts": time.time(),
        }
        try:
            runs = arm_runner.list_user_runs(self.user.id)
        finally:
            arm_runner._jobs.pop(run_id, None)
        row = next(r for r in runs if r["run_id"] == run_id)
        self.assertEqual(row["run_type"], "prompt_debug")
        self.assertEqual(row["page_url"], "/ai/admin/arm/prompt-debug/")
