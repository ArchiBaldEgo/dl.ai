"""Дополнительные тесты ai/admin/find_error_cases.py."""

from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.test import RequestFactory, TestCase
from django.utils import timezone

from ai.admin.find_error_cases import (
    FindErrorCaseAdmin,
    FindErrorCaseGroupAdmin,
    FindErrorCaseLabelInline,
    FindErrorCodeAdmin,
    FindErrorImportBatchAdmin,
    _fetch_statement_for_group,
    _unique_source_ref,
)
from ai.admin.site import ai_admin_site
from ai.integrations.dl_api_client import DLApiError
from ai.models import (
    AIAccessGroup,
    AIAdminGroupPermission,
    FindErrorCase,
    FindErrorCaseGroup,
    FindErrorCaseLabel,
    FindErrorImportBatch,
    FindErrorCode,
    ProgrammingLanguage,
)

from .helpers import _AdminViewRequestMixin


class FindErrorCasesAdminExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.staff = get_user_model().objects.create_user(
            username="fec_staff", password="x", is_staff=True,
        )
        self.superuser = get_user_model().objects.create_superuser(
            username="fec_super", password="x", email="s@example.com",
        )
        self.outsider = get_user_model().objects.create_user(
            username="fec_outsider", password="x",
        )
        self.language = ProgrammingLanguage.objects.create(language_name="PascalFEC")
        self.group = FindErrorCaseGroup.objects.create(
            dataset="fec_ds", name="Группа FEC", source_ref="fec_ds/group",
            programming_language=self.language, dl_node_id=321, dl_course_id=7,
            statement="Старое условие",
        )
        self.case = FindErrorCase.objects.create(
            group=self.group, name="Кейс FEC", source_ref="fec_ds/group/case",
            code="program x; begin end.", status=FindErrorCase.STATUS_DRAFT,
        )

    def _req(self, user=None, method="get", path="/ai/admin/"):
        return self._admin_request(user or self.staff, method=method, path=path)

    def _messages(self, request):
        return [str(message) for message in request._messages]

    # --- вспомогательные функции -------------------------------------------

    def test_unique_source_ref_increments_until_free(self):
        self.assertEqual(
            _unique_source_ref(FindErrorCaseGroup, "manual/Свободно"),
            "manual/Свободно",
        )
        FindErrorCaseGroup.objects.create(
            dataset="manual", name="A", source_ref="manual/Занято",
        )
        FindErrorCaseGroup.objects.create(
            dataset="manual", name="B", source_ref="manual/Занято (2)",
        )
        self.assertEqual(
            _unique_source_ref(FindErrorCaseGroup, "manual/Занято"),
            "manual/Занято (3)",
        )

    def test_fetch_statement_for_group_edge_cases(self):
        group_without_node = FindErrorCaseGroup.objects.create(
            dataset="fec_ds", name="Без узла", source_ref="fec_ds/no-node",
        )
        ok, message = _fetch_statement_for_group(
            group_without_node, self._req(),
        )
        self.assertFalse(ok)
        self.assertIn("нет dl_node_id", message)

        with patch(
            "ai.admin.find_error_cases.resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.admin.find_error_cases.fetch_task_info",
            return_value={"statement": "   "},
        ):
            ok, message = _fetch_statement_for_group(self.group, self._req())
        self.assertFalse(ok)
        self.assertIn("пустое условие", message)
        self.group.refresh_from_db()
        self.assertEqual(self.group.statement, "Старое условие")

        self.group.dl_node_id = None
        self.group.save(update_fields=["dl_node_id"])

    # --- отображаемые колонки групп ----------------------------------------

    def test_group_columns_and_annotated_queryset(self):
        admin_obj = FindErrorCaseGroupAdmin(FindErrorCaseGroup, ai_admin_site)
        request = self._req()

        self.assertEqual(admin_obj.language_column(self.group), "PascalFEC")
        group_no_lang = FindErrorCaseGroup.objects.create(
            dataset="fec_ds", name="Без языка", source_ref="fec_ds/no-lang",
        )
        self.assertEqual(admin_obj.language_column(group_no_lang), "—")

        self.assertEqual(admin_obj.reference_column(self.group), "—")
        self.group.reference_code = "program ref; begin end."
        self.group.reference_source = "manual"
        self.assertEqual(admin_obj.reference_column(self.group), "Вручную")

        self.assertIn("nid=321", admin_obj.node_column(self.group))
        self.assertIn("dl.gsu.by", admin_obj.node_column(self.group))
        group_no_lang.dl_node_id = None
        self.assertEqual(admin_obj.node_column(group_no_lang), "—")

        qs = admin_obj.get_queryset(request)
        annotated = qs.get(pk=self.group.pk)
        self.assertEqual(annotated.case_count, 1)
        self.assertEqual(admin_obj.cases_count(annotated), 1)
        # Без аннотации — fallback на obj.cases.count().
        self.assertEqual(admin_obj.cases_count(group_no_lang), 0)

        # Редактирование отдаёт полный fieldsets с импортными полями.
        edit_fields = [
            name for _title, options in admin_obj.get_fieldsets(
                request, self.group,
            )
            for name in options["fields"]
        ]
        for field in ("dataset", "source_ref", "statement_source", "reference_code"):
            self.assertIn(field, edit_fields)

    def test_group_save_model_preserves_and_updates_timestamps(self):
        admin_obj = FindErrorCaseGroupAdmin(FindErrorCaseGroup, ai_admin_site)
        request = self._req()
        old_stamp = timezone.now() - timedelta(days=2)
        self.group.statement_updated_at = old_stamp
        self.group.statement_source = "dl"
        self.group.save(update_fields=["statement_updated_at", "statement_source"])

        # Условие не изменилось — метка остаётся прежней.
        self.group.statement = "Старое условие"
        admin_obj.save_model(
            request, self.group,
            SimpleNamespace(initial={"statement": "Старое условие"}),
            change=True,
        )
        self.group.refresh_from_db()
        self.assertEqual(self.group.statement_updated_at, old_stamp)
        self.assertEqual(self.group.statement_source, "dl")
        self.assertEqual(self.group.source_ref, "fec_ds/group")

        # Условие изменилось — метка обновляется.
        self.group.statement = "Новое условие"
        admin_obj.save_model(
            request, self.group,
            SimpleNamespace(initial={"statement": "Старое условие"}),
            change=True,
        )
        self.group.refresh_from_db()
        self.assertGreater(self.group.statement_updated_at, old_stamp)

        # Пустое условие новое — метка не ставится.
        blank = FindErrorCaseGroup(name="Пустое", statement="")
        admin_obj.save_model(
            request, blank, SimpleNamespace(initial={}), change=False,
        )
        blank.refresh_from_db()
        self.assertIsNone(blank.statement_updated_at)
        self.assertEqual(blank.dataset, "manual")
        self.assertEqual(blank.source_ref, "manual/Пустое")
        self.assertEqual(blank.statement_source, "")

    def test_group_actions_fetch_and_mark_verified(self):
        admin_obj = FindErrorCaseGroupAdmin(FindErrorCaseGroup, ai_admin_site)

        # Успешное обновление.
        request = self._req()
        with patch(
            "ai.admin.find_error_cases.resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.admin.find_error_cases.fetch_task_info",
            return_value={"statement": "Свежее условие"},
        ):
            admin_obj.fetch_statement_from_dl(request, [self.group])
        self.assertIn("Условие обновлено из DL: 1.", self._messages(request))
        self.group.refresh_from_db()
        self.assertEqual(self.group.statement, "Свежее условие")
        self.assertEqual(self.group.statement_source, "dl")

        # Только неудачи → предупреждение и итог «Ни одно условие не обновлено.».
        self.group.dl_node_id = None
        self.group.save(update_fields=["dl_node_id"])
        request = self._req()
        admin_obj.fetch_statement_from_dl(request, [self.group])
        messages = self._messages(request)
        self.assertTrue(any("нет dl_node_id" in m for m in messages))
        self.assertIn("Ни одно условие не обновлено.", messages)

        # Смесь успеха и неудачи → успех + предупреждение, без итога о нуле.
        self.group.dl_node_id = 321
        self.group.save(update_fields=["dl_node_id"])
        failed = FindErrorCaseGroup.objects.create(
            dataset="fec_ds", name="Пропуск", source_ref="fec_ds/skip",
        )
        request = self._req()
        with patch(
            "ai.admin.find_error_cases.resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.admin.find_error_cases.fetch_task_info",
            return_value={"statement": "Ещё условие"},
        ):
            admin_obj.fetch_statement_from_dl(request, [self.group, failed])
        messages = self._messages(request)
        self.assertIn("Условие обновлено из DL: 1.", messages)
        self.assertTrue(any("Пропуск" in m for m in messages))
        self.assertNotIn("Ни одно условие не обновлено.", messages)

        # DLApiError → сообщение об ошибке и ранний выход.
        request = self._req()
        with patch(
            "ai.admin.find_error_cases.resolve_dl_session_id", return_value="",
        ):
            admin_obj.fetch_statement_from_dl(request, [self.group])
        messages = self._messages(request)
        self.assertTrue(any("Нет активной сессии DL" in m for m in messages))
        self.assertFalse(any("обновлено" in m for m in messages))

        request = self._req()
        admin_obj.mark_verified(request, FindErrorCase.objects.filter(pk=self.case.pk))
        self.assertIn("Помечено проверенными: 1 программ.", self._messages(request))
        self.case.refresh_from_db()
        self.assertEqual(self.case.status, FindErrorCase.STATUS_VERIFIED)

    # --- inline -------------------------------------------------------------

    def test_label_inline_non_code_field_uses_regular_widget(self):
        inline = FindErrorCaseLabelInline(FindErrorCase, ai_admin_site)
        field = inline.formfield_for_dbfield(
            FindErrorCaseLabel._meta.get_field("text"), self._req(),
        )
        self.assertIsInstance(field, forms.CharField)
        self.assertNotIsInstance(field.widget, forms.Select)

    # --- FindErrorCaseAdmin -------------------------------------------------

    def test_case_columns_fieldsets_and_queryset(self):
        admin_obj = FindErrorCaseAdmin(FindErrorCase, ai_admin_site)
        request = self._req()

        self.assertEqual(admin_obj.codes_column(self.case), "—")
        FindErrorCaseLabel.objects.create(case=self.case, code=3, text="ошибка")
        FindErrorCaseLabel.objects.create(case=self.case, code=22, text="ещё")
        qs = admin_obj.get_queryset(request)
        annotated = qs.get(pk=self.case.pk)
        self.assertEqual(admin_obj.codes_column(annotated), "error_3, error_22")
        # prefetch_related должен отдать метки без отдельного запроса.
        with self.assertNumQueries(0):
            list(annotated.labels.all())

        edit_fields = [
            name for _title, options in admin_obj.get_fieldsets(
                request, self.case,
            )
            for name in options["fields"]
        ]
        for field in ("source_ref", "source_hash", "labels_status"):
            self.assertIn(field, edit_fields)

    def test_case_save_model_preserves_existing_values(self):
        admin_obj = FindErrorCaseAdmin(FindErrorCase, ai_admin_site)
        request = self._req()
        case = FindErrorCase.objects.create(
            group=self.group, name="Существующий", source_ref="custom/ref",
            code="x", created_by=self.superuser,
        )
        admin_obj.save_model(
            request, case, SimpleNamespace(initial={}), change=True,
        )
        case.refresh_from_db()
        self.assertEqual(case.source_ref, "custom/ref")
        self.assertEqual(case.created_by, self.superuser)

        # Автоссылка с суффиксом при коллизии.
        FindErrorCase.objects.create(
            group=self.group, name="Дубль", source_ref="fec_ds/group/Дубль",
            code="x",
        )
        dup = FindErrorCase(group=self.group, name="Дубль", code="y")
        admin_obj.save_model(request, dup, SimpleNamespace(initial={}), change=False)
        dup.refresh_from_db()
        self.assertEqual(dup.source_ref, "fec_ds/group/Дубль (2)")

    def test_case_status_actions(self):
        admin_obj = FindErrorCaseAdmin(FindErrorCase, ai_admin_site)
        qs = FindErrorCase.objects.filter(pk=self.case.pk)

        request = self._req()
        admin_obj.mark_ready(request, qs)
        self.assertIn("Готовы: 1.", self._messages(request))
        self.case.refresh_from_db()
        self.assertEqual(self.case.status, FindErrorCase.STATUS_READY)

        request = self._req()
        admin_obj.mark_verified(request, qs)
        self.assertIn("Проверены: 1.", self._messages(request))
        self.case.refresh_from_db()
        self.assertEqual(self.case.status, FindErrorCase.STATUS_VERIFIED)

        request = self._req()
        admin_obj.mark_draft(request, qs)
        self.assertIn("Черновики: 1.", self._messages(request))
        self.case.refresh_from_db()
        self.assertEqual(self.case.status, FindErrorCase.STATUS_DRAFT)

    def test_case_fetch_statement_action(self):
        admin_obj = FindErrorCaseAdmin(FindErrorCase, ai_admin_site)
        qs = FindErrorCase.objects.filter(pk=self.case.pk)

        # Успех.
        request = self._req()
        with patch(
            "ai.admin.find_error_cases.resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.admin.find_error_cases.fetch_task_info",
            return_value={"statement": "Условие из DL"},
        ):
            admin_obj.fetch_statement_from_dl(request, qs)
        self.assertIn("Условие обновлено для групп: 1.", self._messages(request))
        self.group.refresh_from_db()
        self.assertEqual(self.group.statement, "Условие из DL")

        # Пустое условие → warning, без summary успеха.
        request = self._req()
        with patch(
            "ai.admin.find_error_cases.resolve_dl_session_id", return_value="DLSID",
        ), patch(
            "ai.admin.find_error_cases.fetch_task_info",
            return_value={"statement": ""},
        ):
            admin_obj.fetch_statement_from_dl(request, qs)
        messages = self._messages(request)
        self.assertTrue(any("пустое условие" in m for m in messages))
        self.assertFalse(any("обновлено для групп" in m for m in messages))

        # DLApiError → error message и ранний выход.
        request = self._req()
        with patch(
            "ai.admin.find_error_cases.fetch_task_info",
            side_effect=DLApiError("DL недоступен"),
        ), patch(
            "ai.admin.find_error_cases.resolve_dl_session_id", return_value="DLSID",
        ):
            admin_obj.fetch_statement_from_dl(request, qs)
        self.assertIn("DL недоступен", self._messages(request))

    def test_delete_permissions_and_other_admins(self):
        case_admin = FindErrorCaseAdmin(FindErrorCase, ai_admin_site)
        group_admin = FindErrorCaseGroupAdmin(FindErrorCaseGroup, ai_admin_site)
        batch_admin = FindErrorImportBatchAdmin(FindErrorImportBatch, ai_admin_site)
        code_admin = FindErrorCodeAdmin(FindErrorCode, ai_admin_site)

        for admin_obj in (case_admin, group_admin, batch_admin):
            self.assertTrue(
                admin_obj.has_delete_permission(self._req(self.staff)),
            )
            self.assertTrue(
                admin_obj.has_delete_permission(self._req(self.superuser)),
            )
            self.assertFalse(
                admin_obj.has_delete_permission(self._req(self.outsider)),
            )
        self.assertFalse(
            batch_admin.has_add_permission(self._req(self.staff)),
        )

        # Владелец ключа page.prompt_lab видит справочник кодов и импорт-батчи.
        key_user = get_user_model().objects.create_user(
            username="fec_key", password="x",
        )
        perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.prompt_lab",
            defaults={"label": "Лаборатория", "section": "page"},
        )
        group, _ = AIAccessGroup.objects.get_or_create(name="fec_key_group")
        group.permissions.add(perm)
        group.users.add(key_user)
        self.assertTrue(code_admin.has_view_permission(self._req(key_user)))
        self.assertTrue(batch_admin.has_view_permission(self._req(key_user)))
        self.assertFalse(
            batch_admin.has_delete_permission(self._req(key_user)),
        )
        self.assertFalse(
            code_admin.has_view_permission(self._req(AnonymousUser())),
        )
