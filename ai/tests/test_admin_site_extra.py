"""Дополнительные тесты ai/admin/site.py (_extra)."""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlencode

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.core.cache import cache
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings

from ai.admin.site import (
    AIAdminSite,
    _hide_nav_sections,
    _is_admin_login_path,
    _is_admin_logout_path,
    _is_admin_set_password_path,
    _redirect_to_dl,
    _session_matches_external_id,
    ai_admin_site,
)
from ai.models import AIAppSettings, Prompt

from .helpers import _AdminViewRequestMixin


class AdminSiteHelpersTests(SimpleTestCase):
    def test_hide_nav_sections_filters_and_drops_empty_apps(self):
        app_list = [
            {"name": "auth", "models": [
                {"object_name": "User"},
                {"object_name": "Group"},
            ]},
            {"name": "ai", "models": [
                {"object_name": "Task"},
                {"object_name": "UpdateLog"},
                {"object_name": "Prompt"},
            ]},
            {"name": "empty", "models": [
                {"object_name": "User"},
            ]},
            {"name": "no_models"},
        ]
        filtered = _hide_nav_sections(app_list)
        self.assertEqual(
            [(app["name"], [m["object_name"] for m in app["models"]])
             for app in filtered],
            [("auth", ["Group"]), ("ai", ["Prompt"])],
        )
        # Исходный список не мутирован.
        self.assertEqual(
            [m["object_name"] for m in app_list[0]["models"]],
            ["User", "Group"],
        )

    def test_admin_path_helpers_normalize_query_and_trailing_slash(self):
        for fn, base in (
            (_is_admin_login_path, "/ai/admin/login"),
            (_is_admin_logout_path, "/ai/admin/logout"),
            (_is_admin_set_password_path, "/ai/admin/set-password"),
        ):
            with self.subTest(fn=fn.__name__):
                self.assertTrue(fn(base))
                self.assertTrue(fn(base + "/"))
                self.assertTrue(fn(base + "/?next=/ai/admin/"))
                self.assertTrue(fn(base + "?x=1"))
                self.assertFalse(fn(base + "/other/"))
                self.assertFalse(fn(""))
                self.assertFalse(fn(None))
                self.assertFalse(fn("/ai/admin/"))

    def test_redirect_to_dl_uses_env_and_default(self):
        with patch.dict(os.environ, {"EXTERNAL_AUTH_REDIRECT_URL": "https://dl.example/"}):
            response = _redirect_to_dl(SimpleNamespace())
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://dl.example/")

        with patch.dict(os.environ, {}, clear=True):
            response = _redirect_to_dl(SimpleNamespace())
        self.assertEqual(response["Location"], "https://dl.gsu.by")

    def test_build_ai_nav_apps_defaults_hidden_unknown_and_order(self):
        tools = [
            ("Система", "B", "ModB", "/b", True, "★", "подсказка"),
            ("ARM", "A", "ModA", "/a", True),               # без icon/hint
            ("ARM", "C", "ModC", "/c", True, "i"),          # без hint
            ("ARM", "Hidden", "User", "/h", True),
            ("Промпты", "Invisible", "ModI", "/i", False),
            ("Неизвестная", "U", "ModU", "/u", True),
        ]
        apps = AIAdminSite()._build_ai_nav_apps(SimpleNamespace(), tools=tools)
        # Неизвестная группа не входит в group_order; пустая «Промпты» — тоже.
        self.assertEqual([app["name"] for app in apps], ["ARM", "Система"])
        arm, system = apps
        self.assertEqual(arm["app_label"], "ai-tools-arm")
        self.assertEqual(arm["app_url"], "#")
        self.assertTrue(arm["has_module_perms"])
        self.assertEqual(
            [(m["object_name"], m["icon"], m["hint"]) for m in arm["models"]],
            [("ModA", "", ""), ("ModC", "i", "")],
        )
        self.assertEqual(system["app_label"], "ai-tools-system")
        self.assertEqual(system["models"][0]["icon"], "★")
        self.assertEqual(system["models"][0]["hint"], "подсказка")

    def test_build_ai_nav_apps_unknown_only_returns_empty(self):
        apps = AIAdminSite()._build_ai_nav_apps(
            SimpleNamespace(),
            tools=[("Неизвестная", "U", "ModU", "/u", True, "i", "h")],
        )
        self.assertEqual(apps, [])

    def test_user_role_label_priority(self):
        user = SimpleNamespace()
        with patch("ai.admin.site.is_developer_user", return_value=True):
            self.assertEqual(
                AIAdminSite._user_role_label(user, True, True, True),
                "Суперпользователь",
            )
            self.assertEqual(
                AIAdminSite._user_role_label(user, False, True, True),
                "Администратор",
            )
            self.assertEqual(
                AIAdminSite._user_role_label(user, False, False, True),
                "Разработчик",
            )
        with patch("ai.admin.site.is_developer_user", return_value=False):
            self.assertEqual(
                AIAdminSite._user_role_label(user, False, False, True),
                "Разработчик промптов",
            )
            self.assertEqual(
                AIAdminSite._user_role_label(user, False, False, False),
                "Пользователь",
            )


class SessionMatchesTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="sm-user", password="x")

    def _request(self, user):
        return SimpleNamespace(user=user)

    def test_empty_id_or_missing_or_anonymous_user_returns_false(self):
        self.assertFalse(_session_matches_external_id(self._request(None), "42"))
        self.assertFalse(_session_matches_external_id(
            self._request(SimpleNamespace(is_authenticated=False, pk=1)), "42",
        ))
        req = SimpleNamespace(user=SimpleNamespace(is_authenticated=True, pk=1))
        self.assertFalse(_session_matches_external_id(req, ""))

    def test_provisioned_tag_wins_without_db(self):
        req = self._request(self.user)
        req._ai_provisioned_user = SimpleNamespace(pk=self.user.pk)
        with patch("ai.models.ExternalDLAccount.objects") as manager:
            self.assertTrue(_session_matches_external_id(req, "42"))
            manager.select_related.assert_not_called()

        req._ai_provisioned_user = SimpleNamespace(pk=self.user.pk + 1)
        with patch("ai.models.ExternalDLAccount.objects") as manager:
            self.assertFalse(_session_matches_external_id(req, "42"))
            manager.select_related.assert_not_called()

    def test_fallback_db_lookup_when_provisioned_missing_or_without_pk(self):
        req = self._request(self.user)
        req._ai_provisioned_user = SimpleNamespace(pk=None)
        with patch("ai.models.ExternalDLAccount.objects") as manager:
            manager.select_related.return_value.filter.return_value.first.return_value = (
                SimpleNamespace(user_id=self.user.pk)
            )
            self.assertTrue(_session_matches_external_id(req, "42"))
        manager.select_related.return_value.filter.assert_called_with(
            external_user_id="42",
        )

        with patch("ai.models.ExternalDLAccount.objects") as manager:
            manager.select_related.return_value.filter.return_value.first.return_value = (
                SimpleNamespace(user_id=self.user.pk + 1)
            )
            self.assertFalse(_session_matches_external_id(req, "42"))

        with patch("ai.models.ExternalDLAccount.objects") as manager:
            manager.select_related.return_value.filter.return_value.first.return_value = None
            self.assertFalse(_session_matches_external_id(req, "42"))

    def test_db_exception_returns_false(self):
        req = self._request(self.user)
        with patch("ai.models.ExternalDLAccount.objects") as manager:
            manager.select_related.return_value.filter.side_effect = RuntimeError("db")
            self.assertFalse(_session_matches_external_id(req, "42"))


class HasPermissionBranchTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.active = SimpleNamespace(is_authenticated=True, is_active=True, pk=1)

    def _request(self, path, user=None):
        request = self.factory.get(path)
        request.user = user if user is not None else self.active
        return request

    def test_anonymous_and_inactive_rejected(self):
        self.assertFalse(ai_admin_site.has_permission(self._request(
            "/ai/admin/", SimpleNamespace(is_authenticated=False),
        )))
        inactive = SimpleNamespace(is_authenticated=True, is_active=False, pk=1)
        self.assertFalse(ai_admin_site.has_permission(self._request(
            "/ai/admin/", inactive,
        )))

    def test_login_and_logout_paths_allowed_without_external_id(self):
        for path in ("/ai/admin/login/", "/ai/admin/logout/"):
            with self.subTest(path=path), patch(
                "ai.admin.site.get_external_user_id_from_request", return_value="",
            ):
                self.assertTrue(ai_admin_site.has_permission(self._request(path)))

    def test_set_password_path_branches(self):
        path = "/ai/admin/set-password/"
        with patch("ai.admin.site.get_external_user_id_from_request", return_value=""):
            self.assertFalse(ai_admin_site.has_permission(self._request(path)))
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="42"), \
                patch("ai.admin.site._session_matches_external_id", return_value=False):
            self.assertFalse(ai_admin_site.has_permission(self._request(path)))
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="42"), \
                patch("ai.admin.site._session_matches_external_id", return_value=True), \
                patch("ai.admin.site.can_access_admin", return_value=False):
            self.assertFalse(ai_admin_site.has_permission(self._request(path)))
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="42"), \
                patch("ai.admin.site._session_matches_external_id", return_value=True), \
                patch("ai.admin.site.can_access_admin", return_value=True):
            self.assertTrue(ai_admin_site.has_permission(self._request(path)))

    def test_regular_admin_path_branches(self):
        path = "/ai/admin/ai/"
        with patch("ai.admin.site.get_external_user_id_from_request", return_value=""):
            self.assertFalse(ai_admin_site.has_permission(self._request(path)))
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="42"), \
                patch("ai.admin.site._session_matches_external_id", return_value=False):
            self.assertFalse(ai_admin_site.has_permission(self._request(path)))
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="42"), \
                patch("ai.admin.site._session_matches_external_id", return_value=True), \
                patch("ai.admin.site.can_access_admin", return_value=False):
            self.assertFalse(ai_admin_site.has_permission(self._request(path)))
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="42"), \
                patch("ai.admin.site._session_matches_external_id", return_value=True), \
                patch("ai.admin.site.can_access_admin", return_value=True):
            self.assertTrue(ai_admin_site.has_permission(self._request(path)))


class AdminViewBranchTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_user(
            username="site-super", password="x",
            is_superuser=True, is_staff=True,
        )
        self._wrapped = ai_admin_site.admin_view(lambda request: HttpResponse("ok"))

    def test_apply_view_as_skipped_for_switcher_endpoints_and_path(self):
        cases = [
            ("ai_view_as_select", "/ai/admin/whatever/", False),
            ("ai_view_as_groups", "/ai/admin/whatever/", False),
            (None, "/ai/admin/view-as/select/", False),
            ("ai_prompt_changelist", "/ai/admin/ai/prompt/", True),
        ]
        for url_name, path, expected in cases:
            with self.subTest(url_name=url_name, path=path):
                request = self._admin_request(self.superuser, path=path)
                request.resolver_match = SimpleNamespace(
                    url_name=url_name, app_name="other",
                )
                with patch(
                    "ai.admin.site.get_external_user_id_from_request",
                    return_value="42",
                ), patch("ai.admin.guest_mode.apply_view_as_user") as apply:
                    response = self._wrapped(request)
                self.assertEqual(response.status_code, 200)
                if expected:
                    apply.assert_called_once_with(request)
                else:
                    apply.assert_not_called()

    def test_broken_dlsid_logs_out_and_redirects_to_dl(self):
        request = self._admin_request(self.superuser, path="/ai/admin/ai/")
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="",
        ), patch("ai.admin.site.auth_logout") as logout, patch.dict(
            os.environ, {"EXTERNAL_AUTH_REDIRECT_URL": "https://dl.example/"},
        ):
            response = self._wrapped(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "https://dl.example/")
        logout.assert_called_once_with(request)

    def test_set_password_path_exempt_from_dlsid_and_usable_password_redirect(self):
        request = self._admin_request(self.superuser, path="/ai/admin/set-password/")
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="",
        ), patch.object(ai_admin_site, "has_permission", return_value=True):
            response = self._wrapped(request)
        self.assertEqual(response.status_code, 200)

        user = get_user_model().objects.create_user(
            username="unusable-site", password=None, is_superuser=True, is_staff=True,
        )
        user.set_unusable_password()
        user.save(update_fields=["password"])
        request = self._admin_request(user, path="/ai/admin/ai/")
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="42",
        ):
            response = self._wrapped(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            "/ai/admin/set-password/?" + urlencode({"next": "/ai/admin/ai/"}),
        )

        # POST с unusable password не редиректится на set-password.
        request = self._admin_request(user, method="post", path="/ai/admin/ai/")
        request.resolver_match = None
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="42",
        ):
            response = self._wrapped(request)
        self.assertEqual(response.status_code, 200)

        # GET на саму set-password тоже не зацикливается.
        request = self._admin_request(user, path="/ai/admin/set-password/")
        request.resolver_match = None
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="",
        ), patch.object(ai_admin_site, "has_permission", return_value=True):
            response = self._wrapped(request)
        self.assertEqual(response.status_code, 200)

    def test_no_marker_without_admin_access_redirects_to_login(self):
        user = get_user_model().objects.create_user(username="plain-site", password="x")
        request = self._admin_request(user, path="/ai/admin/ai/")
        request.session.pop("admin_fresh_auth", None)
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="42",
        ):
            response = self._wrapped(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            "/ai/admin/login/?" + urlencode({"next": "/ai/admin/ai/"}),
        )

    def test_forbidden_model_admin_get_returns_403(self):
        request = self._admin_request(self.superuser, path="/ai/admin/ai/prompt/")
        request.resolver_match = SimpleNamespace(app_name="admin", url_name="x")
        denied = SimpleNamespace(has_module_permission=lambda request: False)
        allowed = SimpleNamespace(has_module_permission=lambda request: True)
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="42",
        ):
            with patch.object(ai_admin_site, "_registry_by_url_name", return_value=denied):
                response = self._wrapped(request)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.content, b"Access denied")

            with patch.object(ai_admin_site, "_registry_by_url_name", return_value=allowed):
                response = self._wrapped(request)
            self.assertEqual(response.status_code, 200)

            with patch.object(ai_admin_site, "_registry_by_url_name", return_value=None):
                response = self._wrapped(request)
            self.assertEqual(response.status_code, 200)

            # POST не проверяется belt-and-braces гейтом.
            post_request = self._admin_request(
                self.superuser, method="post", path="/ai/admin/ai/prompt/",
            )
            post_request.resolver_match = SimpleNamespace(app_name="admin", url_name="x")
            with patch.object(ai_admin_site, "_registry_by_url_name", return_value=denied):
                response = self._wrapped(post_request)
            self.assertEqual(response.status_code, 200)


class RegistryByUrlNameTests(TestCase):
    def test_match_by_all_module_url_names_and_rejections(self):
        model_admin = ai_admin_site._registry[Prompt]
        for suffix in ("changelist", "add", "change", "delete", "history"):
            with self.subTest(suffix=suffix):
                request = SimpleNamespace(
                    resolver_match=SimpleNamespace(
                        app_name=ai_admin_site.name,
                        url_name=f"ai_prompt_{suffix}",
                    ),
                )
                self.assertIs(ai_admin_site._registry_by_url_name(request), model_admin)
        self.assertIsNone(ai_admin_site._registry_by_url_name(
            SimpleNamespace(resolver_match=None),
        ))
        self.assertIsNone(ai_admin_site._registry_by_url_name(
            SimpleNamespace(resolver_match=SimpleNamespace(
                app_name="other", url_name="ai_prompt_changelist",
            )),
        ))
        self.assertIsNone(ai_admin_site._registry_by_url_name(
            SimpleNamespace(resolver_match=SimpleNamespace(
                app_name=ai_admin_site.name, url_name="ai_unknown_changelist",
            )),
        ))


class LoginBranchTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()

    def test_no_external_id_redirects_to_dl_with_separator(self):
        request = self.factory.get("/ai/admin/login/?next=/ai/admin/ai/")
        expected_next = urlencode({"next": "/ai/admin/ai/"})
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="",
        ), patch.dict(os.environ, {"EXTERNAL_AUTH_REDIRECT_URL": "https://dl.example/auth?x=1"}):
            response = ai_admin_site.login(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(
            response["Location"],
            f"https://dl.example/auth?x=1&{expected_next}",
        )
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="",
        ), patch.dict(os.environ, {}, clear=True):
            response = ai_admin_site.login(request)
        self.assertEqual(
            response["Location"],
            f"https://dl.gsu.by?{expected_next}",
        )

    def test_external_id_redirects_to_safe_next_for_anonymous(self):
        request = self.factory.get("/ai/admin/login/?next=/ai/admin/ai/")
        request.user = AnonymousUser()
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="42",
        ):
            response = ai_admin_site.login(request)
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/ai/admin/ai/")

        unsafe = self.factory.get(
            "/ai/admin/login/?next=" + urlencode({"next": "https://evil.example"}),
        )
        unsafe.user = AnonymousUser()
        with patch(
            "ai.admin.site.get_external_user_id_from_request", return_value="42",
        ):
            response = ai_admin_site.login(unsafe)
        self.assertEqual(response["Location"], "/ai/admin/")

    def test_app_index_redirects_to_admin_index(self):
        response = ai_admin_site.app_index(self.factory.get("/ai/admin/ai/"), "ai")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/ai/admin/")


class AppListAndSettingsUrlTests(TestCase):
    def setUp(self):
        cache.clear()
        self.factory = RequestFactory()

    def test_get_app_list_tags_models_and_hides_sections(self):
        superuser = get_user_model().objects.create_user(
            username="applist-super", password="x",
            is_superuser=True, is_staff=True,
        )
        request = self.factory.get("/ai/admin/")
        request.user = superuser
        request.session = {}
        apps = ai_admin_site.get_app_list(request)
        object_names = {
            model["object_name"]
            for app in apps
            for model in app["models"]
        }
        self.assertNotIn("User", object_names)
        self.assertNotIn("Task", object_names)
        self.assertNotIn("UpdateLog", object_names)
        self.assertIn("Prompt", object_names)
        self.assertIs(request._ai_admin_registry, ai_admin_site._registry)
        for app in apps:
            self.assertTrue(app["models"])
        prompt_model = next(
            model
            for app in apps
            for model in app["models"]
            if model["object_name"] == "Prompt"
        )
        self.assertIs(prompt_model["_model_cls"], Prompt)

    def test_aiappsettings_url_missing_change_and_exception(self):
        with override_settings(AI_PERF_CACHE_TTL=120):
            AIAppSettings.objects.all().delete()
            cache.clear()
            with self.assertNumQueries(1):
                url = AIAdminSite._aiappsettings_url()
            self.assertEqual(url, "/ai/admin/ai/aiappsettings/")
            with self.assertNumQueries(0):
                self.assertEqual(
                    AIAdminSite._aiappsettings_url(),
                    "/ai/admin/ai/aiappsettings/",
                )

            AIAppSettings.objects.create(is_enabled=True)
            with self.assertNumQueries(1):
                url = AIAdminSite._aiappsettings_url()
            self.assertEqual(url, "/ai/admin/ai/aiappsettings/1/change/")
            with self.assertNumQueries(0):
                self.assertEqual(
                    AIAdminSite._aiappsettings_url(),
                    "/ai/admin/ai/aiappsettings/1/change/",
                )

            cache.clear()
            with patch(
                "ai.models.AIAppSettings.objects.values_list",
                side_effect=RuntimeError("table missing"),
            ):
                url = AIAdminSite._aiappsettings_url()
            self.assertEqual(url, "/ai/admin/ai/aiappsettings/")
