"""Дополнительные тесты ai/admin/permissions.py (_extra)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.test import RequestFactory, SimpleTestCase, TestCase

from ai.admin import permissions
from ai.admin.permissions import (
    BASELINE_ACCESS_KEYS,
    _all_access_keys,
    _compute_user_access_keys,
    _view_as_group_pk,
    bump_access_keys_epoch,
    can_access_access_groups,
    can_access_arm,
    can_access_check_ai,
    can_access_db_backups,
    can_access_dl_api_requests,
    can_access_logs,
    can_access_model_status,
    can_access_pinned_runs,
    can_access_prompt_admin,
    can_access_prompt_defaults,
    can_access_prompt_developer_docs,
    can_access_prompt_lab,
    can_access_tasks,
    can_access_test_console,
    can_access_test_data,
    can_access_token_usage,
    can_access_updates,
    can_access_user_models,
    can_edit_access_groups,
    can_edit_prompt,
    filter_app_list_for_user,
    is_developer_user,
    is_prompt_developer_user,
    is_staff_or_superuser,
    is_superuser_user,
    logs_scope_is_own_user,
    user_access_keys,
    user_has_group_name,
    user_has_key,
)
from ai.models import (
    AIAccessGroup,
    AIAdminGroupPermission,
    Prompt,
)

from .helpers import (
    _AdminViewRequestMixin,
    make_developer,
    make_prompt_developer,
)


class PermissionHelperUnitTests(SimpleTestCase):
    def test_view_as_group_pk_and_epoch_bump(self):
        self.assertIsNone(_view_as_group_pk(SimpleNamespace()))
        user = SimpleNamespace(_ai_view_as_group_pk=7)
        self.assertEqual(_view_as_group_pk(user), 7)
        with patch.object(permissions, "_ACCESS_KEYS_EPOCH", 10):
            bump_access_keys_epoch()
            self.assertEqual(permissions._ACCESS_KEYS_EPOCH, 11)

    def test_all_access_keys_cache_hit_and_miss(self):
        with patch("django.core.cache.cache") as cache_mock:
            cache_mock.get.return_value = ("page.a", "page.b")
            self.assertEqual(_all_access_keys(), {"page.a", "page.b"})
            cache_mock.set.assert_not_called()

        with patch("django.core.cache.cache") as cache_mock:
            cache_mock.get.return_value = None
            with patch(
                "ai.admin.permissions.AIAdminGroupPermission.objects.values_list",
                return_value=["page.c", "page.d"],
            ) as values_list:
                self.assertEqual(_all_access_keys(), {"page.c", "page.d"})
        values_list.assert_called_once_with("key", flat=True)
        cache_mock.set.assert_called_once()

    def test_is_staff_or_superuser_branches(self):
        self.assertFalse(is_staff_or_superuser(None))
        self.assertFalse(is_staff_or_superuser(
            SimpleNamespace(is_staff=True, is_superuser=False, is_active=False),
        ))
        self.assertFalse(is_staff_or_superuser(
            SimpleNamespace(is_staff=False, is_superuser=False, is_active=True),
        ))
        self.assertTrue(is_staff_or_superuser(
            SimpleNamespace(is_staff=True, is_superuser=False, is_active=True),
        ))
        self.assertTrue(is_staff_or_superuser(
            SimpleNamespace(is_staff=False, is_superuser=True, is_active=True),
        ))
        # В эмуляции staff/super-обход выключен.
        self.assertFalse(is_staff_or_superuser(
            SimpleNamespace(
                is_staff=True, is_superuser=True, is_active=True,
                _ai_view_as_group_pk=5,
            ),
        ))

    def test_is_superuser_user_branches(self):
        self.assertFalse(is_superuser_user(None))
        self.assertFalse(is_superuser_user(
            SimpleNamespace(is_superuser=True, is_active=False),
        ))
        self.assertFalse(is_superuser_user(
            SimpleNamespace(is_superuser=False, is_active=True),
        ))
        self.assertTrue(is_superuser_user(
            SimpleNamespace(is_superuser=True, is_active=True),
        ))
        self.assertFalse(is_superuser_user(
            SimpleNamespace(is_superuser=True, is_active=True, _ai_view_as_group_pk=1),
        ))
        self.assertFalse(is_superuser_user(SimpleNamespace(is_active=True)))

    def test_user_access_keys_slotted_user_caches_without_setattr(self):
        class SlottedUser:
            __slots__ = ("is_authenticated", "is_active", "pk", "_ai_view_as_group_pk")

        user = SlottedUser()
        user.is_authenticated = True
        user.is_active = True
        user.pk = 3
        user._ai_view_as_group_pk = None
        with patch(
            "ai.admin.permissions._compute_user_access_keys",
            return_value={"page.arm_solve"},
        ) as compute:
            keys = user_access_keys(user)
            self.assertEqual(keys, {"page.arm_solve"})
            # Возвращаемое множество — копия.
            keys.add("mutated")
            again = user_access_keys(user)
        self.assertEqual(again, {"page.arm_solve"})
        # На объекте без __dict__ кэш не сохраняется.
        self.assertEqual(compute.call_count, 2)

    def test_user_has_group_name_slotted_user(self):
        class SlottedUser:
            __slots__ = (
                "is_authenticated", "is_active", "pk", "ai_access_groups",
            )

        class FakeManager:
            def filter(self, name):
                return SimpleNamespace(
                    exists=lambda: name == "Разработчик промптов",
                )

        user = SlottedUser()
        user.is_authenticated = True
        user.is_active = True
        user.pk = 1
        user.ai_access_groups = FakeManager()
        self.assertTrue(is_prompt_developer_user(user))
        self.assertFalse(is_developer_user(user))

    def test_user_has_group_name_inactive_and_anonymous(self):
        for user in (None, SimpleNamespace(is_authenticated=False),
                     SimpleNamespace(is_authenticated=True, is_active=False)):
            self.assertFalse(user_has_group_name(user, "X"))

    def test_can_access_check_ai_inactive_short_circuit(self):
        request = SimpleNamespace(user=SimpleNamespace(
            is_authenticated=True, is_active=False,
        ))
        self.assertFalse(can_access_check_ai(request))

    def test_prompt_developer_docs_branches(self):
        user = SimpleNamespace()
        with patch("ai.admin.permissions.is_staff_or_superuser", return_value=True):
            self.assertTrue(can_access_prompt_developer_docs(user))
        with patch("ai.admin.permissions.is_staff_or_superuser", return_value=False), \
                patch("ai.admin.permissions.user_has_key", return_value=True) as has:
            self.assertTrue(can_access_prompt_developer_docs(user))
        has.assert_called_once_with(user, "docs.prompt_developer")
        with patch("ai.admin.permissions.is_staff_or_superuser", return_value=False), \
                patch("ai.admin.permissions.user_has_key", return_value=False):
            self.assertFalse(can_access_prompt_developer_docs(user))

    def test_can_edit_access_groups_guest_branches(self):
        request = SimpleNamespace(user=SimpleNamespace())
        with patch(
            "ai.admin.permissions.can_access_access_groups", return_value=False,
        ):
            self.assertFalse(can_edit_access_groups(request))
        with patch(
            "ai.admin.permissions.can_access_access_groups", return_value=True,
        ), patch("ai.admin.guest_mode.is_viewing_as_guest", return_value=True):
            self.assertFalse(can_edit_access_groups(request))
        with patch(
            "ai.admin.permissions.can_access_access_groups", return_value=True,
        ), patch("ai.admin.guest_mode.is_viewing_as_guest", return_value=False):
            self.assertTrue(can_edit_access_groups(request))

    def test_filter_app_list_empty_and_registry_none(self):
        self.assertIsNone(filter_app_list_for_user(None, SimpleNamespace()))
        empty = []
        self.assertIs(filter_app_list_for_user(empty, SimpleNamespace()), empty)

        request = SimpleNamespace(user=None)
        model = {"object_name": "Prompt"}
        app_list = [{"app_label": "ai", "models": [model]}]
        filtered = filter_app_list_for_user(app_list, request)
        # Без registry все модели считаются доступными.
        self.assertEqual(filtered[0]["models"], [model])

    def test_filter_app_list_registry_lookup_branches(self):
        class FakeModel:
            pass

        hidden_admin = SimpleNamespace(has_module_permission=lambda request: False)
        allowed_admin = SimpleNamespace(has_module_permission=lambda request: True)
        registry = {FakeModel: hidden_admin}

        # 1) _model_cls есть в registry — используем admin по классу.
        model_by_cls = {"object_name": "FakeModel", "_model_cls": FakeModel}
        request = SimpleNamespace(
            user=None,
            _ai_admin_registry=registry,
            _show_arm_link_cached=True,
        )
        filtered = filter_app_list_for_user(
            [{"app_label": "ai", "models": [model_by_cls]}], request,
        )
        self.assertEqual(filtered[0]["models"], [])

        # 2) _model_cls нет в registry — fallback по object_name.
        model_by_name = {"object_name": "FakeModel"}
        filtered = filter_app_list_for_user(
            [{"app_label": "ai", "models": [model_by_name]}], request,
        )
        self.assertEqual(filtered[0]["models"], [])

        # 3) _model_cls None + object_name совпал — fallback по имени.
        model_no_cls = {"object_name": "FakeModel", "_model_cls": None}
        filtered = filter_app_list_for_user(
            [{"app_label": "ai", "models": [model_no_cls]}], request,
        )
        self.assertEqual(filtered[0]["models"], [])

        # 4) object_name не совпал вообще — model_admin None => модель видна.
        unknown = {"object_name": "UnknownModel"}
        filtered = filter_app_list_for_user(
            [{"app_label": "ai", "models": [unknown]}], request,
        )
        self.assertEqual(filtered[0]["models"], [unknown])

        # 5) admin разрешил — модель видна.
        registry[FakeModel] = allowed_admin
        filtered = filter_app_list_for_user(
            [{"app_label": "ai", "models": [model_by_cls]}], request,
        )
        self.assertEqual(filtered[0]["models"], [model_by_cls])

        # 6) пустая AI-группа: с кастомной ссылкой остаётся, без — удаляется.
        no_link_request = SimpleNamespace(
            user=None, _ai_admin_registry=registry,
        )
        self.assertEqual(
            filter_app_list_for_user([{"app_label": "ai", "models": []}], no_link_request),
            [],
        )
        kept = filter_app_list_for_user(
            [{"app_label": "ai"}],
            SimpleNamespace(user=None, _show_arm_link_cached=True),
        )
        self.assertEqual(kept, [{"app_label": "ai", "models": []}])

        # 7) AI-группа без моделей, но is_pd/is_staff — остаётся.
        pd_user = SimpleNamespace(is_authenticated=True, is_active=True, pk=1)
        with patch("ai.admin.permissions.is_prompt_developer_user", return_value=True), \
                patch("ai.admin.permissions.is_staff_or_superuser", return_value=False):
            kept = filter_app_list_for_user(
                [{"app_label": "ai", "models": []}],
                SimpleNamespace(user=pd_user),
            )
        self.assertEqual(kept, [{"app_label": "ai", "models": []}])


class CanAccessAnonymousTests(SimpleTestCase):
    def test_all_can_access_helpers_reject_anonymous(self):
        request = SimpleNamespace(user=AnonymousUser())
        checks = [
            can_access_arm,
            can_access_model_status,
            can_access_prompt_admin,
            can_access_prompt_defaults,
            can_access_tasks,
            can_access_test_console,
            can_access_pinned_runs,
            can_access_token_usage,
            can_access_dl_api_requests,
            can_access_user_models,
            can_access_prompt_lab,
            can_access_check_ai,
            can_access_test_data,
            can_access_access_groups,
            can_access_updates,
            can_access_logs,
        ]
        for check in checks:
            with self.subTest(check=check.__name__):
                self.assertFalse(check(request))
        self.assertFalse(can_access_prompt_developer_docs(AnonymousUser()))
        self.assertFalse(can_edit_access_groups(request))
        self.assertFalse(logs_scope_is_own_user(AnonymousUser()))
        self.assertFalse(logs_scope_is_own_user(None))

    def test_logs_key_variants(self):
        user = SimpleNamespace(is_authenticated=True, is_active=True)
        request = SimpleNamespace(user=user)
        with patch("ai.admin.permissions.is_staff_or_superuser", return_value=False):
            for keys, expected in (
                ({"page.logs"}, True),
                ({"page.logs_own"}, True),
                ({"page.logs_all"}, True),
                ({"page.other"}, False),
                (set(), False),
            ):
                with self.subTest(keys=keys), patch(
                    "ai.admin.permissions.user_access_keys", return_value=keys,
                ):
                    self.assertEqual(can_access_logs(request), expected)
        with patch("ai.admin.permissions.is_staff_or_superuser", return_value=True):
            self.assertTrue(can_access_logs(request))

    def test_logs_scope_own_user_variants(self):
        user = SimpleNamespace(is_authenticated=True, is_active=True, pk=1)
        with patch("ai.admin.permissions.is_staff_or_superuser", return_value=True):
            self.assertFalse(logs_scope_is_own_user(user))
        with patch("ai.admin.permissions.is_staff_or_superuser", return_value=False):
            for keys, expected in (
                ({"page.logs_all"}, False),
                ({"page.logs", "page.logs_all"}, False),
                ({"page.logs"}, True),
                ({"page.logs_own"}, True),
                ({"page.other"}, False),
                (set(), False),
            ):
                with self.subTest(keys=keys), patch(
                    "ai.admin.permissions.user_access_keys", return_value=keys,
                ):
                    self.assertEqual(logs_scope_is_own_user(user), expected)


class PermissionsDbTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.plain = self.user_model.objects.create_user(username="perm-plain", password="x")
        self.staff = self.user_model.objects.create_user(
            username="perm-staff", password="x", is_staff=True,
        )
        self.superuser = self.user_model.objects.create_superuser(
            username="perm-super", password="x", email="s@example.com",
        )
        self.key_holder = self.user_model.objects.create_user(
            username="perm-key", password="x",
        )
        self.group = AIAccessGroup.objects.create(name="PermsExtraGroup")
        perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.test_data",
            defaults={"label": "Test data", "section": "page"},
        )
        self.group.permissions.add(perm)
        self.group.users.add(self.key_holder)

    def _prompt(self, owner, name="Prompt"):
        return Prompt.objects.create(
            prompt_name_ru=name,
            prompt_text_ru="text",
            owner=owner,
        )

    def test_user_has_group_name_cache_view_as_and_epoch(self):
        real_group = AIAccessGroup.objects.create(name="PermsRealGroup")
        other_group = AIAccessGroup.objects.create(name="PermsOtherGroup")
        user = self.user_model.objects.create_user(username="perm-group", password="x")
        real_group.users.add(user)
        self.assertTrue(user_has_group_name(user, "PermsRealGroup"))
        self.assertFalse(user_has_group_name(user, "PermsOtherGroup"))
        self.assertIn("_ai_group_name_cache", user.__dict__)
        # Повторный вызов берёт значение из request-scoped кэша.
        with patch.object(user.ai_access_groups, "filter") as filter_mock:
            self.assertTrue(user_has_group_name(user, "PermsRealGroup"))
            self.assertFalse(user_has_group_name(user, "PermsOtherGroup"))
        filter_mock.assert_not_called()

        # Членство отозвали в БД — сигнал m2m сразу поднимает эпоху,
        # и request-scoped кэш перестаёт действовать.
        real_group.users.remove(user)
        self.assertFalse(user_has_group_name(user, "PermsRealGroup"))
        real_group.users.add(user)
        self.assertTrue(user_has_group_name(user, "PermsRealGroup"))
        bump_access_keys_epoch()
        self.assertTrue(user_has_group_name(user, "PermsRealGroup"))

        # В эмуляции "Посмотреть как…" смотрим ровно выбранную группу.
        user.__dict__["_ai_view_as_group_pk"] = other_group.pk
        self.assertFalse(user_has_group_name(user, "PermsRealGroup"))
        self.assertTrue(user_has_group_name(user, "PermsOtherGroup"))
        # Несуществующая группа эмуляции → False.
        user.__dict__["_ai_view_as_group_pk"] = 999999
        self.assertFalse(user_has_group_name(user, "PermsRealGroup"))

    def test_is_prompt_developer_and_developer_delegate_to_groups(self):
        self.assertTrue(is_prompt_developer_user(self._make_pd()))
        self.assertFalse(is_developer_user(self.plain))
        dev = self.user_model.objects.create_user(username="perm-dev", password="x")
        make_developer(dev)
        self.assertTrue(is_developer_user(dev))

    def _make_pd(self):
        user = self.user_model.objects.create_user(username="perm-pd", password="x")
        make_prompt_developer(user)
        return user

    def test_user_access_keys_superuser_baseline_and_groups(self):
        all_keys = user_access_keys(self.superuser)
        self.assertIn("page.test_data", all_keys)
        # Возвращается копия, мутация не ломает кэш.
        all_keys.add("mutated")
        self.assertNotIn("mutated", user_access_keys(self.superuser))

        staff_keys = user_access_keys(self.staff)
        self.assertTrue(BASELINE_ACCESS_KEYS <= staff_keys)
        self.assertNotIn("page.test_data", staff_keys)

        holder_keys = user_access_keys(self.key_holder)
        self.assertIn("page.test_data", holder_keys)
        # Не-staff без page.admin baseline не получает.
        self.assertFalse(BASELINE_ACCESS_KEYS <= holder_keys)

        plain_keys = user_access_keys(self.plain)
        self.assertEqual(plain_keys, set())

    def test_user_access_keys_view_as_and_missing_group(self):
        group = AIAccessGroup.objects.create(name="PermsViewAsNoAdmin")
        perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.only_group",
            defaults={"label": "Only", "section": "page"},
        )
        group.permissions.add(perm)
        keys = _compute_user_access_keys(self.superuser, group.pk)
        self.assertEqual(keys, {"page.only_group"})
        self.assertEqual(_compute_user_access_keys(self.superuser, 999999), set())

        admin_group = AIAccessGroup.objects.create(name="PermsViewAsAdmin")
        admin_perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.admin",
            defaults={"label": "Admin", "section": "page"},
        )
        admin_group.permissions.add(admin_perm)
        keys = _compute_user_access_keys(self.plain, admin_group.pk)
        self.assertIn("page.admin", keys)
        self.assertTrue(BASELINE_ACCESS_KEYS <= keys)
        # Реальные группы пользователя в эмуляции игнорируются.
        self.assertNotIn("page.test_data", keys)

    def test_user_access_keys_short_circuits_for_bad_users(self):
        self.assertEqual(user_access_keys(None), set())
        self.assertEqual(user_access_keys(AnonymousUser()), set())
        inactive = self.user_model.objects.create_user(
            username="perm-inactive", password="x", is_active=False,
        )
        self.assertEqual(user_access_keys(inactive), set())

    def test_user_has_key_superuser_and_group(self):
        self.assertTrue(user_has_key(self.superuser, "page.nonexistent"))
        self.assertTrue(user_has_key(self.key_holder, "page.test_data"))
        self.assertFalse(user_has_key(self.plain, "page.test_data"))

    def test_can_access_prompt_defaults_and_test_data(self):
        request = SimpleNamespace(user=self.plain)
        self.assertFalse(can_access_prompt_defaults(request))
        self.assertFalse(can_access_test_data(request))
        self.assertTrue(can_access_prompt_defaults(
            SimpleNamespace(user=self.superuser),
        ))
        self.assertTrue(can_access_test_data(
            SimpleNamespace(user=self.key_holder),
        ))
        self.assertTrue(can_access_test_data(
            SimpleNamespace(user=self.superuser),
        ))

    def test_can_edit_prompt_branches(self):
        owner = self.user_model.objects.create_user(username="perm-owner", password="x")
        editor = self.user_model.objects.create_user(username="perm-editor", password="x")
        prompt = self._prompt(owner, "Owned")
        prompt.editors.add(editor)

        self.assertFalse(can_edit_prompt(None, prompt))
        self.assertFalse(can_edit_prompt(AnonymousUser(), prompt))
        self.assertFalse(can_edit_prompt(self.plain, prompt))
        self.assertFalse(can_edit_prompt(self.plain, None))

        self.assertTrue(can_edit_prompt(self.staff, None))
        staff_own = self._prompt(self.staff, "StaffOwned")
        self.assertTrue(can_edit_prompt(self.staff, staff_own))
        # Staff не правит чужой промпт без editor/edit_others.
        self.assertFalse(can_edit_prompt(self.staff, prompt))
        # Редактору нужно базовое право page.prompt_admin (не только строка
        # в editors): его даёт группа, как в проде.
        editor_group = AIAccessGroup.objects.create(name="PermsPromptAdmin")
        prompt_admin_perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.prompt_admin",
            defaults={"label": "Prompt admin", "section": "page"},
        )
        editor_group.permissions.add(prompt_admin_perm)
        editor_group.users.add(editor)
        self.assertTrue(can_edit_prompt(editor, prompt))
        # Без базового права членство в editors само по себе не помогает.
        bare_editor = self.user_model.objects.create_user(
            username="perm-bare-editor", password="x",
        )
        prompt.editors.add(bare_editor)
        self.assertFalse(can_edit_prompt(bare_editor, prompt))
        stranger = self.user_model.objects.create_user(username="perm-stranger", password="x")
        self.assertFalse(can_edit_prompt(stranger, prompt))
        self.assertTrue(can_edit_prompt(self.superuser, prompt))

        inactive_staff = self.user_model.objects.create_user(
            username="perm-inactive-staff", password="x", is_staff=True,
            is_active=False,
        )
        self.assertFalse(can_edit_prompt(inactive_staff, prompt))

        # «Перезаписывать чужие» открывает доступ постороннему staff.
        edit_group = AIAccessGroup.objects.create(name="PermsEditOthers")
        edit_perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.prompt_admin.edit_others",
            defaults={"label": "Edit others", "section": "page"},
        )
        edit_group.permissions.add(edit_perm, prompt_admin_perm)
        edit_group.users.add(stranger)
        self.assertTrue(can_edit_prompt(stranger, prompt))

        # Владелец без базового права (plain) не может править даже свой.
        owner_plain = self.user_model.objects.create_user(
            username="perm-owner-plain", password="x",
        )
        own_prompt = self._prompt(owner_plain, "OwnedPlain")
        self.assertFalse(can_edit_prompt(owner_plain, own_prompt))
        make_prompt_developer(owner_plain)
        self.assertTrue(can_edit_prompt(owner_plain, own_prompt))

    def test_can_access_helpers_for_holders_and_staff(self):
        # Держатель ключа с явно выданными правами.
        for key in (
            *sorted(BASELINE_ACCESS_KEYS),
            "page.model_status", "page.tasks", "page.test_console",
            "page.tokens", "page.dl_api_requests", "page.user_models",
            "page.prompt_lab", "page.updates", "page.check_ai",
            "page.groups", "page.db_backups",
        ):
            perm, _ = AIAdminGroupPermission.objects.get_or_create(
                key=key, defaults={"label": key, "section": "page"},
            )
            self.group.permissions.add(perm)

        requests = {
            "key_holder": SimpleNamespace(user=self.key_holder),
            "staff": SimpleNamespace(user=self.staff),
            "plain": SimpleNamespace(user=self.plain),
            "superuser": SimpleNamespace(user=self.superuser),
        }
        # Staff получает все staff/super-гейты и baseline; key-only страницы
        # (tasks/test_console/check_ai/test_data/groups) — только по ключам.
        staff_expectations = [
            (can_access_arm, True),
            (can_access_model_status, True),
            (can_access_prompt_admin, True),
            (can_access_prompt_defaults, True),
            (can_access_tasks, False),
            (can_access_test_console, False),
            (can_access_pinned_runs, True),
            (can_access_token_usage, True),
            (can_access_dl_api_requests, True),
            (can_access_user_models, True),
            (can_access_prompt_lab, True),
            (can_access_updates, True),
            (can_access_check_ai, False),
            (can_access_test_data, False),
            (can_access_access_groups, False),
            (can_access_db_backups, False),
        ]
        for check, expected in staff_expectations:
            with self.subTest(staff_check=check.__name__):
                self.assertEqual(check(requests["staff"]), expected)

        holder_checks = [
            can_access_arm, can_access_model_status, can_access_prompt_admin,
            can_access_prompt_defaults, can_access_tasks, can_access_test_console,
            can_access_pinned_runs, can_access_token_usage,
            can_access_dl_api_requests, can_access_user_models,
            can_access_prompt_lab, can_access_updates, can_access_check_ai,
            can_access_test_data, can_access_access_groups, can_access_logs,
            can_access_db_backups,
        ]
        for check in holder_checks:
            with self.subTest(holder_check=check.__name__):
                self.assertTrue(check(requests["key_holder"]))
                self.assertTrue(check(requests["superuser"]))
                self.assertFalse(check(requests["plain"]))


class AccessGroupsViewAsTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_user(
            username="perm-viewas-super", password="x",
            is_superuser=True, is_staff=True,
        )

    def test_can_edit_access_groups_denied_inside_view_as(self):
        group = self._view_as_group("PermsViewAsGroups", ["page.groups"])
        request = self._admin_request(self.superuser, path="/ai/admin/")
        self._enter_view_as(request, group)
        self.assertTrue(can_access_access_groups(request))
        self.assertFalse(can_edit_access_groups(request))
        self._leave_view_as(self.superuser)

    def test_get_app_list_for_view_as_group_keeps_ai_app(self):
        from ai.admin.site import ai_admin_site

        group = self._view_as_group("PermsViewAsAI", ["page.admin"])
        request = self._admin_request(self.superuser, path="/ai/admin/")
        self._enter_view_as(request, group)
        apps = ai_admin_site.get_app_list(request)
        self._leave_view_as(self.superuser)
        # В эмуляции page.admin без модельных прав AI-приложение остаётся
        # ради кастомных ссылок.
        self.assertIn("ai", [app["app_label"] for app in apps])
