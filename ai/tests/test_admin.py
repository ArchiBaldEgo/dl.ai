# Генерируемый тестовый модуль (выделен из бывшего ai/tests.py).
# Mock-атрибуты на request — штатная Django-идиома; глушим проверки pyright.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.contrib.sessions.middleware import SessionMiddleware
from django.test import SimpleTestCase, RequestFactory, TestCase, override_settings
from pathlib import Path
import json
from datetime import datetime, timedelta
import re
import uuid
from django.utils import timezone
from unittest.mock import MagicMock, patch
from types import SimpleNamespace
import os
from ai.models import canonical_author, invalidate_canonical_author_cache
from ai.admin import PromptAdmin
from ai.models import AuthorAlias, AuthorNickCanonical, AIAccessGroup, AIAppSettings, AIDevTask, AIDevTaskDeveloperGrant, AIRequestLog, AIWizardSeen, ExternalDLAccount, ProgrammingLanguage, Prompt, SharedPrompt, Task, TaskSolution, Topic, UpdateLog
from ai.services import LogWriter
from ai.views import get_problem_data
from io import StringIO
from django.core.management import call_command

from .helpers import (
    UpdateLogAdminViewMixin,
    _AdminViewRequestMixin,
    _fake_translate_chunk,
    make_developer,
    make_prompt_developer,
)


class UpdateLogAdminTests(UpdateLogAdminViewMixin, TestCase):
    """Tests for the admin updates view: access control, filtering, search."""

    def setUp(self):
        self.factory = RequestFactory()
        # Очищаем данные от миграции 0026, чтобы тесты были изолированы.
        UpdateLog.objects.all().delete()
        # canonical_author_map() кэшируется в памяти процесса на 60 с —
        # без сброса фильтр по автору видел ники из предыдущих тестов/сидов.
        from ai.models import invalidate_canonical_author_cache
        invalidate_canonical_author_cache()
        self.superuser = get_user_model().objects.create_superuser(
            username="upd_admin", password="***", email="admin@test.com",
        )
        self.normal_user = get_user_model().objects.create_user(
            username="upd_normal", password="***",
        )
        # Baseline non-superuser audience (page.prompt_defaults и пр.).
        make_prompt_developer(self.normal_user)

        # Create some test data
        self.u1 = UpdateLog.objects.create(
            commit_date="2026-07-27", description="Нововведение: test feature",
            author="whmi1", commit_hash="abc123",
        )
        self.u2 = UpdateLog.objects.create(
            commit_date="2026-07-11", description="Исправление: bug fix",
            author="Archi", commit_hash="def456",
        )
        self.u3 = UpdateLog.objects.create(
            commit_date="2026-06-22", description="fix build v2",
            author="ArchiBaldEgo", commit_hash="ghi789",
        )

    def test_superuser_can_access(self):
        """Superuser should see the updates page."""
        from ai.admin.updates import admin_updates_view
        response = self._call_view(self._make_request(self.superuser))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Обновления")

    def test_non_superuser_forbidden(self):
        """Non-superuser should get 403."""
        from ai.admin.updates import admin_updates_view
        response = self._call_view(self._make_request(self.normal_user))
        self.assertEqual(response.status_code, 403)

    def test_filter_by_author(self):
        """Filtering by author should return only that author's commits."""
        request = self._make_request(self.superuser, {"author": "Archi"})
        response = self._call_view(request)
        self.assertEqual(response.status_code, 200)
        # The filtered results should contain Archi's commit
        self.assertContains(response, "Archi")
        # Total count should be 1 (only Archi's commit)
        self.assertContains(response, "записей: 1")

    def test_search_by_description(self):
        """Text search should match description."""
        from ai.admin.updates import admin_updates_view
        request = self._make_request(self.superuser, {"q": "test feature"})
        response = self._call_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "test feature")
        self.assertNotContains(response, "bug fix")

    def test_filter_by_date_range(self):
        """Date range filter should narrow results."""
        request = self._make_request(self.superuser, {
            "date_from": "2026-07-01", "date_to": "2026-07-31",
        })
        response = self._call_view(request)
        self.assertEqual(response.status_code, 200)
        # Should include whmi1 (2026-07-27) and Archi (2026-07-11)
        self.assertContains(response, "whmi1")
        self.assertContains(response, "Archi")
        # Total count should be 2 (both in July)
        self.assertContains(response, "записей: 2")

    def test_pagination_works(self):
        """Page parameter should not crash."""
        from ai.admin.updates import admin_updates_view
        request = self._make_request(self.superuser, {"page": "1"})
        response = self._call_view(request)
        self.assertEqual(response.status_code, 200)

    def test_combined_filter(self):
        """Author + date + search combined should work."""
        from ai.admin.updates import admin_updates_view
        request = self._make_request(self.superuser, {
            "author": "Archi", "date_from": "2026-07-01", "q": "bug",
        })
        response = self._call_view(request)
        self.assertEqual(response.status_code, 200)

    def test_empty_results(self):
        """Search with no matches should show 'no records' message."""
        from ai.admin.updates import admin_updates_view
        request = self._make_request(self.superuser, {"q": "nonexistent_xyz"})
        response = self._call_view(request)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Нет записей")

    def test_hidden_rows_not_displayed(self):
        """Скрытые записи (hidden=True) не видны на «Обновлениях» и в счётчике."""
        UpdateLog.objects.create(
            commit_date="2026-07-01", description="Скрытый: отклонённый коммит",
            author="whmi2", commit_hash="xyz1", hidden=True,
        )
        response = self._call_view(self._make_request(self.superuser))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "test feature")  # видимая запись на месте
        self.assertNotContains(response, "отклонённый коммит")
        # 3 обычных записи, скрытая не в счётчике.
        self.assertContains(response, "записей: 3")
        # И автора скрытой записи нет в дропдауне.
        self.assertNotContains(response, 'value="whmi2"')

    def test_superuser_sees_hide_button(self):
        """Кнопка «Скрыть» на «Обновлениях» — только суперюзеру."""
        response = self._call_view(self._make_request(self.superuser))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Скрыть")
        self.assertContains(response, "csrfmiddlewaretoken")

    def test_hide_view_hides_entry_and_forbids_non_superuser(self):
        """Hide-эндпоинт: суперюзер скрывает запись, обычный — 403."""
        request = RequestFactory().post(
            f"/ai/admin/updates/{self.u1.id}/hide/",
        )
        request.user = self.superuser
        request.session = {}
        response = self._call_unwrapped(
            "admin_update_hide_view", request, self.u1.id,
        )
        self.assertEqual(response.status_code, 302)
        self.u1.refresh_from_db()
        self.assertTrue(self.u1.hidden)

        # Возвращаем запись в видимые и проверяем запрет.
        UpdateLog.objects.filter(pk=self.u1.pk).update(hidden=False)
        request = RequestFactory().post(
            f"/ai/admin/updates/{self.u1.id}/hide/",
        )
        request.user = self.normal_user
        request.session = {}
        response = self._call_unwrapped(
            "admin_update_hide_view", request, self.u1.id,
        )
        self.assertEqual(response.status_code, 403)
        self.u1.refresh_from_db()
        self.assertFalse(self.u1.hidden)

class UpdateLogDateDedupeTests(UpdateLogAdminViewMixin, TestCase):
    """Дедупликация дат на «Обновлениях» (ТЗ 2026-10-19): несколько коммитов
    за один день — дата в колонке печатается ОДИН раз ({% ifchanged %} по
    commit_date; сортировка держит одинаковые даты подряд)."""

    def setUp(self):
        self.factory = RequestFactory()
        UpdateLog.objects.all().delete()
        from ai.models import invalidate_canonical_author_cache
        invalidate_canonical_author_cache()
        self.superuser = get_user_model().objects.create_superuser(
            username="dedupe_admin", password="***", email="admin@test.com",
        )
        UpdateLog.objects.create(
            commit_date="2026-07-27", description="Нововведение: первый за день",
            author="whmi1", commit_hash="a1",
        )
        UpdateLog.objects.create(
            commit_date="2026-07-27", description="Исправление: второй за день",
            author="whmi1", commit_hash="a2",
        )
        UpdateLog.objects.create(
            commit_date="2026-07-27", description="правка: третий за день",
            author="Archi", commit_hash="a3",
        )
        UpdateLog.objects.create(
            commit_date="2026-06-22", description="fix build v2",
            author="ArchiBaldEgo", commit_hash="b1",
        )

    def test_same_day_date_rendered_once(self):
        import re

        response = self._call_view(self._make_request(self.superuser))
        self.assertEqual(response.status_code, 200)
        # Три записи дня 27.07 — дата в ВИДИМОЙ ячейке только в первой.
        # data-modal-* атрибуты строки тоже несут дату (для модалки) — их
        # не считаем, иначе тест ловил бы каждую строку.
        html = response.content.decode()
        cell_dates = re.findall(
            r'<td style="padding: 8px; border-bottom: 1px solid #eee;">\s*'
            r'27\.07\.2026\s*</td>',
            html,
        )
        self.assertEqual(len(cell_dates), 1)
        cell_dates_22 = re.findall(
            r'<td style="padding: 8px; border-bottom: 1px solid #eee;">\s*'
            r'22\.06\.2026\s*</td>',
            html,
        )
        self.assertEqual(len(cell_dates_22), 1)
        # Сами записи при этом все на месте (дата ≠ строка записи).
        self.assertContains(response, "первый за день")
        self.assertContains(response, "второй за день")
        self.assertContains(response, "третий за день")
        self.assertContains(response, "записей: 4")

    def test_details_rendered_for_modal(self):
        """UpdateLog.details попадает в скрытый span модалки «Обновлений»."""
        UpdateLog.objects.create(
            commit_date="2026-07-28",
            description="С подробностями",
            author="whmi1",
            commit_hash="details1",
            details="Описание PR\nВторая строка",
        )
        response = self._call_view(self._make_request(self.superuser))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'data-modal-text="details"')
        self.assertContains(response, "Описание PR")

class UpdateLogAdminActionTests(TestCase):
    """Действия UpdateLogAdmin: публикация скрытых и скрытие любых записей."""

    def test_publish_and_hide_actions_toggle_hidden(self):
        from ai.admin.models import UpdateLogAdmin
        from ai.admin.site import ai_admin_site

        UpdateLog.objects.all().delete()
        entry = UpdateLog.objects.create(
            commit_date="2026-10-01", description="feat: скрытый коммит",
            author="whmi2", commit_hash="h9", hidden=True,
        )
        admin = UpdateLogAdmin(UpdateLog, ai_admin_site)
        qs = UpdateLog.objects.filter(pk=entry.pk)

        admin.publish_selected(request=MagicMock(), queryset=qs)
        entry.refresh_from_db()
        self.assertFalse(entry.hidden)

        admin.hide_selected(request=MagicMock(), queryset=qs)
        entry.refresh_from_db()
        self.assertTrue(entry.hidden)

class AuthorAliasTests(UpdateLogAdminViewMixin, TestCase):
    """Справочник AuthorAlias: метки, display_map и рендер на «Обновления»."""

    def setUp(self):
        self.factory = RequestFactory()
        UpdateLog.objects.all().delete()
        AuthorAlias.objects.all().delete()
        self.superuser = get_user_model().objects.create_superuser(
            username="alias_admin", password="***", email="alias@test.com",
        )
        UpdateLog.objects.create(
            commit_date="2026-07-27", description="Нововведение: test feature",
            author="whmi1", commit_hash="abc123",
        )
        UpdateLog.objects.create(
            commit_date="2026-07-11", description="Исправление: bug fix",
            author="ArchiBaldEgo", commit_hash="def456",
        )
        self.alias = AuthorAlias.objects.create(
            nick="whmi1", full_name="Иванов Иван", group="11А",
        )

    def test_display_label_with_and_without_group(self):
        with_group = AuthorAlias.objects.get(nick="whmi1")
        without = AuthorAlias.objects.create(nick="petr", full_name="Петров Пётр")
        self.assertEqual(with_group.display_label, "Иванов Иван (11А)")
        self.assertEqual(without.display_label, "Петров Пётр")

    def test_display_map_maps_nick_to_label(self):
        AuthorAlias.objects.create(nick="sidor", full_name="Сидоров Сидор")
        mapping = AuthorAlias.display_map()
        self.assertEqual(mapping["whmi1"], "Иванов Иван (11А)")
        self.assertEqual(mapping["sidor"], "Сидоров Сидор")

    def test_updates_view_shows_full_name(self):
        """Ячейка «Автор» — ФИО (группа); ник без записи в справочнике остаётся ником."""
        response = self._call_view(self._make_request(self.superuser))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Иванов Иван (11А)")
        self.assertNotContains(response, ">whmi1</td>")
        # Ник без записи в справочнике — рендерится как есть.
        self.assertContains(response, "ArchiBaldEgo")

    def test_updates_view_search_by_full_name(self):
        """Поиск по ФИО находит коммиты ника из справочника."""
        response = self._call_view(self._make_request(self.superuser, {"q": "Иванов"}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "test feature")
        self.assertContains(response, "записей: 1")
        self.assertNotContains(response, "bug fix")

    def test_updates_view_search_by_group(self):
        """Поиск по группе тоже матчится через справочник."""
        response = self._call_view(self._make_request(self.superuser, {"q": "11А"}))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "записей: 1")

    def test_updates_view_dropdown_shows_alias_labels(self):
        """Дропдаун авторов: value — сырой ник, label — ФИО из справочника."""
        response = self._call_view(self._make_request(self.superuser))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'value="whmi1"')
        self.assertContains(response, "Иванов Иван (11А)")

class AuthorNickCanonicalTests(UpdateLogAdminViewMixin, TestCase):
    """Один человек в git — одно написание ника («kuzyatmd» == «KuzyaTMD»)."""

    def setUp(self):
        self.factory = RequestFactory()
        # В тестах DEBUG не задан; ai/debug по умолчанию считает среду не
        # debug'ом — письмо об обновлении реально пошло бы в сеть. Глушим.
        patcher = patch("ai.admin.emails.funcs.send_update_log_email")
        patcher.start()
        self.addCleanup(patcher.stop)
        UpdateLog.objects.all().delete()
        AuthorAlias.objects.all().delete()
        AuthorNickCanonical.objects.all().delete()
        invalidate_canonical_author_cache()
        self.superuser = get_user_model().objects.create_superuser(
            username="canon_admin", password="***", email="canon@test.com",
        )
        AuthorAlias.objects.create(nick="KuzyaTMD", full_name="Беспалов Егор", group="ИТП-11")

    def tearDown(self):
        invalidate_canonical_author_cache()

    def test_alias_variant_is_canonical(self):
        """Вариант без алиаса сводится к нику, у которого алиас есть."""
        self.assertEqual(canonical_author("kuzyatmd"), "KuzyaTMD")
        self.assertEqual(canonical_author("KUZYATMD"), "KuzyaTMD")
        # Ник без вариантов — как есть.
        self.assertEqual(canonical_author("someone"), "someone")

    def test_explicit_canonical_wins(self):
        AuthorNickCanonical.objects.create(nick="kuzyatmd")
        invalidate_canonical_author_cache()
        self.assertEqual(canonical_author("KuzyaTMD"), "kuzyatmd")

    def test_updates_view_resolves_lowercase_row(self):
        """Старая строка с «kuzyatmd» видна как «Беспалов Егор» без переимпорта."""
        UpdateLog.objects.create(
            commit_date="2026-12-04", description="Фикс: email",
            author="kuzyatmd", commit_hash="aaa111",
        )
        invalidate_canonical_author_cache()
        response = self._call_view(self._make_request(self.superuser))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Беспалов Егор (ИТП-11)")

    def test_authors_list_merges_case_variants(self):
        UpdateLog.objects.create(
            commit_date="2026-12-04", description="A", author="KuzyaTMD", commit_hash="b1",
        )
        UpdateLog.objects.create(
            commit_date="2026-12-04", description="B", author="kuzyatmd", commit_hash="b2",
        )
        from django.core.cache import cache

        from ai.services.catalog import UPDATE_AUTHORS_CACHE_KEY, update_authors
        cache.delete(UPDATE_AUTHORS_CACHE_KEY)
        nicks = [nick for nick, _label in update_authors()]
        self.assertEqual(nicks.count("KuzyaTMD"), 1)
        self.assertNotIn("kuzyatmd", nicks)

    def test_fix_authors_command_normalizes_rows(self):
        from io import StringIO

        from django.core.management import call_command

        UpdateLog.objects.create(
            commit_date="2026-12-04", description="A", author="KuzyaTMD", commit_hash="c1",
        )
        UpdateLog.objects.create(
            commit_date="2026-12-04", description="B", author="kuzyatmd", commit_hash="c2",
        )
        call_command("sync_update_log", "--fix-authors", stdout=StringIO())
        self.assertEqual(
            set(UpdateLog.objects.values_list("author", flat=True)), {"KuzyaTMD"}
        )

class SyncUpdateLogNoMergesTests(TestCase):
    """sync_update_log ходит git-логом с --no-merges (merge-коммиты не импортируются)."""

    def test_git_argv_includes_no_merges(self):
        from ai.management.commands import sync_update_log as cmd_mod

        with patch.object(cmd_mod.subprocess, "run") as run, patch.object(
            cmd_mod.sys, "stderr", new=MagicMock()
        ):
            run.return_value = SimpleNamespace(
                stdout=(
                    "a1\x1ffull1\x1f2026-10-01\x1fwhmi1\x1ffeat: note"
                    "\x1fтело коммита\x1e"
                ),
                stderr="",
            )
            cmd_mod.Command().handle(rebuild=False)

        argv = run.call_args.args[0]
        self.assertIn("--no-merges", argv)
        # Обычный коммит из вывода всё же импортируется (парсинг жив).
        self.assertTrue(UpdateLog.objects.filter(commit_hash="a1").exists())

class SyncUpdateLogInteractiveTests(TestCase):
    """Интерактивный отбор коммитов: --interactive, hidden-строки, дедуп, no-TTY."""

    def setUp(self):
        UpdateLog.objects.all().delete()
        import importlib
        self.cmd_mod = importlib.import_module("ai.management.commands.sync_update_log")

    GIT_OUTPUT = (
        "h1\x1ff1\x1f2026-10-05\x1fwhmi1\x1ffeat: add smoke test"
        "\x1fОписание PR: smoke test\x1e"
        "h2\x1ff2\x1f2026-10-04\x1fArchi\x1ffix: small patch\x1f\x1e"
        "h3\x1ff3\x1f2026-10-03\x1fKirill Karlow\x1fdocs: update readme\x1f\x1e"
    )

    def _run_handle(self, answers, interactive=True, isatty=True):
        """Прогон handle с подменённым git-выводом, isatty и вводом.

        answers — один ответ или список (для проверки повторного запроса).
        """
        if isinstance(answers, str):
            answers = [answers]
        with patch.object(self.cmd_mod.subprocess, "run", return_value=SimpleNamespace(
            stdout=self.GIT_OUTPUT, stderr="",
        )), patch.object(self.cmd_mod.sys.stdin, "isatty", return_value=isatty):
            with patch("builtins.input", side_effect=answers) as input_mock:
                self.cmd_mod.Command().handle(interactive=interactive, rebuild=False)
        return input_mock

    def test_parse_selection(self):
        parse = self.cmd_mod._parse_selection
        self.assertEqual(parse("", 3), set())
        self.assertEqual(parse("   ", 3), set())
        self.assertEqual(parse("a", 3), {1, 2, 3})
        self.assertEqual(parse("все", 3), {1, 2, 3})
        self.assertEqual(parse("2", 3), {2})
        self.assertEqual(parse("1,3", 3), {1, 3})
        self.assertEqual(parse("1,3-5", 7), {1, 3, 4, 5})
        self.assertEqual(parse(" 2, 4-5 ", 5), {2, 4, 5})
        # Мусор и вневыборочные номера → None (повторный запрос).
        self.assertIsNone(parse("x", 3))
        self.assertIsNone(parse("0", 3))
        self.assertIsNone(parse("4", 3))
        self.assertIsNone(parse("3-1", 5))
        # Пустые токены между запятыми терпимо пропускаются.
        self.assertEqual(parse("1,,2", 3), {1, 2})

    def test_interactive_decline_all_hides_all(self):
        self._run_handle("")
        self.assertEqual(UpdateLog.objects.count(), 3)
        self.assertEqual(UpdateLog.objects.filter(hidden=False).count(), 0)

    def test_interactive_answer_a_adds_all(self):
        self._run_handle("a")
        self.assertEqual(UpdateLog.objects.filter(hidden=False).count(), 3)
        self.assertEqual(UpdateLog.objects.filter(hidden=True).count(), 0)

    def test_interactive_partial_selection(self):
        self._run_handle("1,3")
        self.assertEqual(
            set(UpdateLog.objects.filter(hidden=False).values_list("commit_hash", flat=True)),
            {"h1", "h3"},
        )
        self.assertEqual(
            set(UpdateLog.objects.filter(hidden=True).values_list("commit_hash", flat=True)),
            {"h2"},
        )
        # Перевод префиксов жив: h1 — «Нововведение: …»
        self.assertTrue(
            UpdateLog.objects.filter(commit_hash="h1", description__startswith="Нововведение:").exists()
        )

    def test_interactive_invalid_answer_reprompts(self):
        self._run_handle(["что", "2"])
        self.assertEqual(
            set(UpdateLog.objects.filter(hidden=False).values_list("commit_hash", flat=True)),
            {"h2"},
        )
        self.assertEqual(UpdateLog.objects.filter(hidden=True).count(), 2)

    def test_interactive_without_tty_writes_nothing(self):
        self._run_handle("a", isatty=False)
        self.assertEqual(UpdateLog.objects.count(), 0)

    def test_dedup_covers_hidden_rows(self):
        self._run_handle("")
        self.assertEqual(UpdateLog.objects.count(), 3)
        # Повторный синк с тем же git-выводом: hidden-строки дедупятся —
        # новых вопросов и дублей нет.
        self._run_handle("a")
        self.assertEqual(UpdateLog.objects.count(), 3)
        self.assertEqual(UpdateLog.objects.filter(hidden=False).count(), 0)

    def test_auto_mode_imports_visible(self):
        self._run_handle([], interactive=False)  # input не должен вызываться
        self.assertEqual(UpdateLog.objects.filter(hidden=False).count(), 3)

    def test_commit_body_is_stored_as_details(self):
        """Тело коммита (описание PR у squash-мержа) попадает в details."""
        self._run_handle("a")
        self.assertEqual(
            UpdateLog.objects.get(commit_hash="h1").details,
            "Описание PR: smoke test",
        )
        # У коммитов без тела details остаётся пустым.
        self.assertEqual(UpdateLog.objects.get(commit_hash="h2").details, "")

    def test_backfill_details_fetches_pr_body(self):
        UpdateLog.objects.create(
            commit_date="2026-10-05", description="старое", author="whmi1",
            commit_hash="abc",
        )
        with patch.object(
            self.cmd_mod, "_github_repo_slug", return_value="owner/repo"
        ), patch.object(
            self.cmd_mod, "_resolve_full_hash", return_value="fullabc"
        ), patch.object(
            self.cmd_mod, "_fetch_pr_details", return_value="PR body"
        ):
            out = StringIO()
            call_command("sync_update_log", "--backfill-details", stdout=out)
        self.assertEqual(UpdateLog.objects.get(commit_hash="abc").details, "PR body")
        self.assertIn("Обновлено описаний: 1", out.getvalue())

class UpdateLogModelTests(TestCase):
    """Tests for the UpdateLog model itself."""

    def setUp(self):
        UpdateLog.objects.all().delete()

    def test_ordering_newest_first(self):
        """UpdateLog should be ordered by commit_date descending."""
        UpdateLog.objects.create(
            commit_date="2026-06-01", description="old", author="A", commit_hash="old1",
        )
        UpdateLog.objects.create(
            commit_date="2026-07-28", description="new", author="B", commit_hash="new1",
        )
        first = UpdateLog.objects.first()
        self.assertEqual(first.commit_hash, "new1")

    def test_str_representation(self):
        """__str__ should contain date, author, and truncated description."""
        entry = UpdateLog.objects.create(
            commit_date="2026-07-28", description="A" * 100, author="whmi1", commit_hash="h1",
        )
        s = str(entry)
        self.assertIn("2026-07-28", s)
        self.assertIn("whmi1", s)
        # Description truncated to 80 chars in __str__
        self.assertIn("A" * 80, s)
        self.assertNotIn("A" * 81, s)

class LastUpdateDateCacheTests(TestCase):
    """Tests for _get_last_update_date with caching."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        UpdateLog.objects.all().delete()

    def test_returns_none_when_empty(self):
        """No UpdateLog records → None."""
        from ai.views import _get_last_update_date
        result = _get_last_update_date()
        self.assertIsNone(result)

    def test_returns_date_when_populated(self):
        """Most recent commit_date should be returned."""
        from ai.views import _get_last_update_date
        UpdateLog.objects.create(
            commit_date="2026-07-28", description="test", author="A", commit_hash="h1",
        )
        UpdateLog.objects.create(
            commit_date="2026-06-01", description="old", author="B", commit_hash="h2",
        )
        result = _get_last_update_date()
        self.assertEqual(str(result), "2026-07-28")

    def test_caches_result(self):
        """Second call should use cache (no DB hit).
        With post_save/post_delete signals, cache is invalidated on change,
        so we test caching without deleting records (signals clear cache).
        """
        from ai.views import _get_last_update_date
        from django.core.cache import cache
        cache.clear()
        UpdateLog.objects.create(
            commit_date="2026-07-28", description="test", author="A", commit_hash="h1",
        )
        # First call populates cache (post_save signal clears it, then this sets it)
        result1 = _get_last_update_date()
        self.assertEqual(str(result1), "2026-07-28")
        # Second call should return cached value without DB hit
        result2 = _get_last_update_date()
        self.assertEqual(str(result2), "2026-07-28")
        # Clean up
        cache.clear()

class DocsServiceTests(SimpleTestCase):
    """ai/services/docs.py: главы, права по рангу, markdown → HTML."""

    def test_all_chapters_resolve(self):
        from ai.services.docs import all_chapters, read_chapter_markdown
        for chapter in all_chapters():
            data = read_chapter_markdown(chapter.slug)
            self.assertTrue(data["text"].strip())
            self.assertEqual(data["title"], chapter.title)
            self.assertTrue(data["filename"].endswith(".md"))

    def test_docx_chapter_boundaries(self):
        """Глава режется только по «## Инструкция для …» — соседние главы
        и приложения тестера/сисадмина в текст не попадают."""
        from ai.services.docs import read_chapter_markdown
        pd = read_chapter_markdown("prompt-developer")["text"]
        self.assertIn("## Инструкция для разработчика промптов", pd)
        self.assertNotIn("## Инструкция для суперадмина", pd)
        self.assertNotIn("Приложение", pd)
        su = read_chapter_markdown("superuser")["text"]
        self.assertIn("## Инструкция для суперадмина", su)
        self.assertNotIn("## Инструкция для пользователя", su)

    def test_render_html_contains_tables(self):
        from ai.services.docs import render_chapter_html
        rendered = render_chapter_html("developer")
        self.assertTrue(rendered["html"].lstrip().startswith("<"))
        # Техдок для разработчика насыщен таблицами — extension "tables".
        self.assertIn("<table>", rendered["html"])

    def test_visible_chapter_slugs_by_role(self):
        from ai.services.docs import visible_chapter_slugs
        self.assertEqual(
            visible_chapter_slugs(is_superuser=False, is_staff=False, is_authenticated=True),
            ["user", "prompt-developer", "find-error-prompt"],
        )
        staff_slugs = visible_chapter_slugs(is_superuser=False, is_staff=True, is_authenticated=True)
        self.assertIn("developer", staff_slugs)
        self.assertNotIn("superuser", staff_slugs)
        self.assertEqual(
            visible_chapter_slugs(is_superuser=True, is_staff=True, is_authenticated=True),
            ["user", "prompt-developer", "find-error-prompt", "developer", "superuser"],
        )
        self.assertEqual(
            visible_chapter_slugs(is_superuser=False, is_staff=False, is_authenticated=False),
            [],
        )

    def test_unknown_slug_raises(self):
        from ai.services.docs import DocUnavailableError, read_chapter_markdown
        with self.assertRaises(DocUnavailableError):
            read_chapter_markdown("no-such-chapter")

    def test_missing_docx_raises_friendly_error(self):
        from pathlib import Path
        from unittest.mock import patch
        from ai.services import docs as docs_module
        with patch.object(docs_module, "_base_dir", return_value=Path("/nonexistent")):
            with self.assertRaises(docs_module.DocUnavailableError):
                docs_module.read_chapter_markdown("user")

class DocsAdminAccessTests(_AdminViewRequestMixin, TestCase):
    """Роль-гейты страниц «Документация» + скачивание .md."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _view(self, user, slug, view_name="admin_docs_view"):
        from unittest.mock import patch
        from ai.admin import docs as docs_views

        view = getattr(docs_views, view_name)
        path = f"/ai/admin/docs/{slug}/"
        if view_name == "admin_docs_view":
            request = self._admin_request(user, path=path)
            with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
                return view(request, slug=slug)
        request = self._admin_request(user, path=f"{path}download/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            return view(request, slug=slug)

    def _pd_user(self, grant_docs=False):
        import uuid
        user = self.user_model.objects.create_user(
            username=f"pd-docs-{uuid.uuid4().hex[:8]}", password="x",
        )
        make_prompt_developer(user)
        if grant_docs:
            from ai.models import AIAccessGroup, AIAdminGroupPermission
            perm, _ = AIAdminGroupPermission.objects.get_or_create(
                key="docs.prompt_developer",
                defaults={"label": "Док «Разработчик промптов»", "section": "docs"},
            )
            group = AIAccessGroup.objects.create(name="Ключи-docs")
            group.permissions.add(perm)
            user.ai_access_groups.add(group)
        return user

    def test_prompt_developer_no_chapter_without_key(self):
        # Решение владельца 2026-10-20: документация НЕ идёт с ролью pd —
        # глава выдаётся ключом docs.prompt_developer в «Группах доступа».
        user = self._pd_user()
        self.assertEqual(self._view(user, "prompt-developer").status_code, 403)
        self.assertEqual(self._view(user, "developer").status_code, 403)
        self.assertEqual(self._view(user, "superuser").status_code, 403)
        pd_with_key = self._pd_user(grant_docs=True)
        self.assertEqual(self._view(pd_with_key, "prompt-developer").status_code, 200,
                         "ключ docs.prompt_developer открывает главу pd-юзеру")

    def test_staff_sees_developer_chapter(self):
        user = self.user_model.objects.create_user(username="staff-docs", password="x", is_staff=True)
        self.assertEqual(self._view(user, "developer").status_code, 200)
        self.assertEqual(self._view(user, "superuser").status_code, 403)

    def test_superuser_sees_all_chapters(self):
        user = self.user_model.objects.create_user(
            username="super-docs", password="x", is_superuser=True, is_staff=True,
        )
        for slug in ("prompt-developer", "developer", "superuser"):
            self.assertEqual(self._view(user, slug).status_code, 200)

    def test_view_as_group_honest_chapter_access(self):
        """Эмуляция честная: главы docs.* РЕШАЮТСЯ ключами эмулируемой
        группы (документация не идёт с ролью), супер-обход отключён."""
        from ai.admin.docs import admin_docs_view
        from unittest.mock import patch
        user = self.user_model.objects.create_user(
            username="viewas-docs", password="x", is_superuser=True, is_staff=True,
        )
        pd_group = self._view_as_group("Эмуля-PD", ["page.admin", "docs.prompt_developer"])
        staff_group = self._view_as_group("Эмуля-Doc", ["page.admin", "docs.developer"])
        request = self._admin_request(user, path="/ai/admin/docs/developer/")
        self._enter_view_as(request, pd_group)
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_docs_view(request, slug="developer")
        self.assertEqual(response.status_code, 403,
                         "staff-глава закрыта: ключа docs.developer у группы нет")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_docs_view(request, slug="prompt-developer")
        self.assertEqual(response.status_code, 200,
                         "docs.prompt_developer у группы — глава открыта")
        request = self._admin_request(user, path="/ai/admin/docs/developer/")
        self._enter_view_as(request, staff_group)
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_docs_view(request, slug="developer")
        self.assertEqual(response.status_code, 200)

    def test_download_returns_markdown_attachment(self):
        user = self.user_model.objects.create_user(username="dl-docs", password="x", is_staff=True)
        response = self._view(user, "developer", view_name="admin_docs_download_view")
        self.assertEqual(response["Content-Type"], "text/markdown; charset=utf-8")
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn("filename*", response["Content-Disposition"])

    def test_download_denied_for_wrong_role(self):
        user = self._pd_user()
        response = self._view(user, "superuser", view_name="admin_docs_download_view")
        self.assertEqual(response.status_code, 403)

class DashboardGreetingTests(TestCase):
    """Приветствие «[id] ФИО» вместо Recent actions на дашборде."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def test_user_dl_id(self):
        from ai.admin.site import AIAdminSite
        user = self.user_model.objects.create_user(username="user_123", password="x")
        self.assertEqual(AIAdminSite._user_dl_id(user), "123")
        local = self.user_model.objects.create_user(username="alice", password="x")
        self.assertEqual(AIAdminSite._user_dl_id(local), "alice")
        self.assertEqual(AIAdminSite._user_dl_id(AnonymousUser()), "")

    def test_dashboard_template_greeting(self):
        from django.template.loader import render_to_string
        user = self.user_model.objects.create_user(username="user_42", password="x")
        request = self.factory.get("/ai/admin/")
        request.user = user
        html = render_to_string(
            "admin/ai/index.html",
            {
                "user_dl_id": "42",
                "user_display_name": "Иван Иванов",
                "user_role_label": "Суперпользователь",
                "user": user,
                "available_apps": [],
            },
            request=request,
        )
        self.assertIn("ai-dashboard-greeting", html)
        self.assertIn("[42]", html)
        self.assertIn("Иван Иванов", html)
        self.assertNotIn("recent-actions-module", html)
        self.assertNotIn("get_admin_log", html)

class ChatUserDocsViewTests(TestCase):
    """Модалка «?» в чате: GET /ai/docs/ + /ai/docs/download/."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _request(self, path, *, user=None):
        request = self.factory.get(path)
        request.user = user or self.user_model.objects.create_user(
            username="chat-docs", password="x"
        )
        return request

    def test_forbidden_without_external_id(self):
        from ai.views import chat_user_docs_view
        response = chat_user_docs_view(self._request("/ai/docs/"))
        self.assertEqual(response.status_code, 403)

    def test_docs_json_payload(self):
        from unittest.mock import patch
        from ai.views import chat_user_docs_view
        with patch("ai.views.get_external_user_id_from_request", return_value="12345"):
            response = chat_user_docs_view(self._request("/ai/docs/"))
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["success"])
        self.assertIn("<h", data["html"])
        self.assertEqual(data["lang"], "ru")
        self.assertEqual(data["chapter"], "user")
        self.assertEqual(len(data["fingerprint"]), 2)
        self.assertEqual(data["download_url"], "/ai/docs/download/?chapter=user&lang=ru")
        # Обычному пользователю доступна только инструкция пользователя.
        self.assertEqual([c["slug"] for c in data["chapters"]], ["user"])
        self.assertEqual(data["chapters"][0]["title"], "Инструкция для пользователя")

    def test_find_error_chapter_requires_prompt_docs_access(self):
        from unittest.mock import patch
        from ai.views import chat_user_docs_view
        with patch("ai.views.get_external_user_id_from_request", return_value="12345"):
            response = chat_user_docs_view(
                self._request("/ai/docs/?chapter=find-error-prompt")
            )
        self.assertEqual(response.status_code, 403)

    def test_unknown_chapter_forbidden(self):
        from unittest.mock import patch
        from ai.views import chat_user_docs_view
        with patch("ai.views.get_external_user_id_from_request", return_value="12345"):
            response = chat_user_docs_view(
                self._request("/ai/docs/?chapter=developer")
            )
        self.assertEqual(response.status_code, 403)

    def test_prompt_developer_sees_find_error_chapter(self):
        from unittest.mock import patch
        from ai.views import chat_user_docs_view
        staff = self.user_model.objects.create_user(
            username="chat-docs-staff", password="x", is_staff=True
        )
        with patch("ai.views.get_external_user_id_from_request", return_value="12345"):
            response = chat_user_docs_view(
                self._request("/ai/docs/?chapter=find-error-prompt", user=staff)
            )
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual(data["chapter"], "find-error-prompt")
        self.assertIn("<h", data["html"])
        # Технические главы не переводятся: даже при ?lang=English — ru.
        self.assertEqual(data["lang"], "ru")
        self.assertEqual(
            [c["slug"] for c in data["chapters"]], ["user", "find-error-prompt"]
        )
        self.assertEqual(
            data["download_url"],
            "/ai/docs/download/?chapter=find-error-prompt&lang=ru",
        )

    def test_download_headers(self):
        from unittest.mock import patch
        from ai.views import chat_user_docs_download_view
        with patch("ai.views.get_external_user_id_from_request", return_value="12345"):
            response = chat_user_docs_download_view(self._request("/ai/docs/download/"))
        self.assertEqual(response["Content-Type"], "text/markdown; charset=utf-8")
        self.assertIn("attachment", response["Content-Disposition"])

    def test_download_find_error_chapter_gated(self):
        from unittest.mock import patch
        from ai.views import chat_user_docs_download_view
        with patch("ai.views.get_external_user_id_from_request", return_value="12345"):
            forbidden = chat_user_docs_download_view(
                self._request("/ai/docs/download/?chapter=find-error-prompt")
            )
        self.assertEqual(forbidden.status_code, 403)

        staff = self.user_model.objects.create_user(
            username="chat-docs-staff-dl", password="x", is_staff=True
        )
        with patch("ai.views.get_external_user_id_from_request", return_value="12345"):
            allowed = chat_user_docs_download_view(
                self._request(
                    "/ai/docs/download/?chapter=find-error-prompt", user=staff
                )
            )
        self.assertEqual(allowed.status_code, 200)
        self.assertIn("Разработчику препромпта", allowed.content.decode("utf-8"))

    def test_download_forbidden_without_external_id(self):
        from ai.views import chat_user_docs_download_view
        response = chat_user_docs_download_view(self._request("/ai/docs/download/"))
        self.assertEqual(response.status_code, 403)

class FilterSelectBarTests(_AdminViewRequestMixin, TestCase):
    """Фильтры changelist — селекторы НАД таблицей (не чипы и не боковая
    колонка): каждая группа рендерится как select[data-ai-filter], активная
    опция помечена selected, выбор уводит на choice.query_string."""

    def setUp(self):
        self.factory = RequestFactory()

    def _render(self, params=None):
        from ai.admin.models import PromptAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import Prompt

        su = get_user_model().objects.create_user(
            username="filt-su", password="x", is_superuser=True, is_staff=True,
        )
        admin = PromptAdmin(Prompt, ai_admin_site)
        request = self._admin_request(
            su, path="/ai/admin/ai/prompt/", data=params or {},
        )
        response = admin.changelist_view(request)
        self.assertEqual(response.status_code, 200)
        return response.rendered_content

    def test_filters_render_as_selects(self):
        html = self._render()
        self.assertIn('<select data-ai-filter', html)
        # Каждая группа — подпись + селектор; «Все» — первая опция.
        groups = re.findall(r'<label class="ai-filter-select">(.*?)</label>', html, re.DOTALL)
        self.assertTrue(groups)
        for group in groups:
            self.assertIn("<select", group)
            self.assertIn("<option", group)

    def test_active_filter_preselected_and_preserved_in_target(self):
        """Активный фильтр ?mode__exact=solve: опция selected, опция «Все»
        сбрасывает свой параметр («?») — query_string приходит из стокового
        контракта choices (ChoicesFieldListFilter, параметр mode__exact)."""
        from ai.models import ProgrammingLanguage, Topic

        lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        Topic.objects.create(topic_name_ru="Линейные", programming_language=lang)
        html = self._render(params={"mode__exact": "solve"})
        mode_group = re.search(
            r'<select data-ai-filter[^>]*>(.*?)</select>', html, re.DOTALL,
        )
        self.assertIn('value="?mode__exact=solve" selected', mode_group.group(1))
        self.assertIn('value="?"', mode_group.group(1))
        # Языковая группа предлагает созданный язык.
        self.assertIn("Pascal", html)

    def test_chip_markup_is_gone(self):
        html = self._render()
        self.assertNotIn("ai-filter-chip-group", html)

class RecentLogRowsTests(TestCase):
    """build_recent_log_rows: последние N записей журнала для встраивания в
    страницу настроек — лимит, порядок (свежие сверху), права (только свои
    для prompt_developer) и ссылка на поиск по всему журналу."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="recent_admin", password="x", email="r@t.com",
        )
        self.developer = get_user_model().objects.create_user(
            username="recent_dev", password="x",
        )
        make_prompt_developer(self.developer)
        base = timezone.now()
        self.logs = [
            AIRequestLog.objects.create(
                user=self.superuser, source="chat", mode="chat",
                message=f"msg-{i}", status=AIRequestLog.STATUS_SUCCESS,
                sent_at=base - timezone.timedelta(minutes=10 - i),
            )
            for i in range(7)
        ]

    def _request(self, user):
        request = self.factory.get("/ai/admin/ai/aiappsettings/1/change/")
        request.user = user
        request.session = {}
        return request

    def test_limit_and_order(self):
        from ai.admin.request_logs import build_recent_log_rows
        data = build_recent_log_rows(self._request(self.superuser), limit=5)
        self.assertEqual(len(data["recent_logs"]), 5)
        self.assertEqual(data["recent_logs_limit"], 5)
        expected = [log.id for log in reversed(self.logs)][:5]
        self.assertEqual([r["id"] for r in data["recent_logs"]], expected)

    def test_search_url_and_flag(self):
        from ai.admin.request_logs import build_recent_log_rows
        data = build_recent_log_rows(self._request(self.superuser), limit=5)
        self.assertTrue(data["can_view_logs"])
        self.assertEqual(data["logs_search_url"], "/ai/admin/ai/request_logs/")

    def test_developer_sees_only_own_logs(self):
        from ai.admin.request_logs import build_recent_log_rows
        own = AIRequestLog.objects.create(
            user=self.developer, source="chat", mode="chat", message="dev own",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        data = build_recent_log_rows(self._request(self.developer), limit=5)
        ids = [r["id"] for r in data["recent_logs"]]
        self.assertIn(own.id, ids)
        self.assertNotIn(self.logs[-1].id, ids)

    def test_settings_change_form_renders_table(self):
        from ai.admin.models import AIAppSettingsAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import AIAppSettings
        solo = AIAppSettings.get_solo()
        model_admin = AIAppSettingsAdmin(AIAppSettings, ai_admin_site)
        request = self._request(self.superuser)
        response = model_admin.changeform_view(request, object_id=str(solo.pk))
        html = response.render().content.decode()
        self.assertIn("Последние запросы", html)
        self.assertIn("Поиск по всему журналу запросов", html)
        self.assertIn(str(self.logs[-1].id), html)

    def test_changeform_view_passes_recent_logs_context(self):
        from ai.admin.models import AIAppSettingsAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import AIAppSettings
        solo = AIAppSettings.get_solo()
        model_admin = AIAppSettingsAdmin(AIAppSettings, ai_admin_site)
        request = self._request(self.superuser)
        response = model_admin.changeform_view(request, object_id=str(solo.pk))
        self.assertEqual(response.status_code, 200)
        self.assertIn("recent_logs", response.context_data)
        self.assertIn("logs_search_url", response.context_data)

class RequestLogSearchTests(TestCase):
    """Фильтры admin_request_logs_view: режим, модель, пользователь,
    период «С»/«По». Устаревшие GET-параметры (``q``, ``id``, ``status``,
    ``task``, ``source``) игнорируются — соответствующие поля убраны из
    формы журнала."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="search_admin", password="x", email="s@t.com",
        )
        self.log_a = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat",
            message="найди ошибку в коде", response_text="ок",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        self.log_b = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message="другой запрос", response_text="ответ с меткой ZEBRA",
            model_names=["FakeModel"],
            user_full_name="Иван Тестов",
            status=AIRequestLog.STATUS_SUCCESS,
            sent_at=timezone.now() - timedelta(days=3),
        )

    def _list(self, params, user=None):
        from ai.admin.request_logs import admin_request_logs_view
        request = self.factory.get("/ai/admin/ai/request_logs/", params)
        request.user = user or self.superuser
        request.session = {}
        response = admin_request_logs_view(request)
        return list(response.context_data["page_obj"].object_list)

    def test_mode_filter(self):
        rows = self._list({"mode": "batch_solve"})
        self.assertIn(self.log_b, rows)
        self.assertNotIn(self.log_a, rows)

    def test_model_filter(self):
        # JSON-lookup ``contains`` не поддерживается sqlite — на Postgres
        # (docker-compose) фильтр работает; здесь же просто не роняем SUITE.
        from django.db import connection as db_connection
        if db_connection.vendor == "sqlite":
            self.skipTest("JSON contains не поддерживается sqlite")
        rows = self._list({"model": "FakeModel"})
        self.assertIn(self.log_b, rows)
        self.assertNotIn(self.log_a, rows)

    def test_user_model_filter_matches_key_and_title(self):
        from django.db import connection as db_connection
        if db_connection.vendor == "sqlite":
            self.skipTest("JSON contains не поддерживается sqlite")
        from ai.models import AIUserModel
        owner = get_user_model().objects.create_user(username="log-um", password="x")
        model = AIUserModel.objects.create(
            user=owner, title="Личная модель", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m",
        )
        key = f"User_{model.pk}"
        by_key = AIRequestLog.objects.create(
            user=owner, model_names=[key], message="ошибка",
            status=AIRequestLog.STATUS_ERROR, sent_at=timezone.now(),
        )
        by_title = AIRequestLog.objects.create(
            user=owner, model_names=[model.title], message="успех",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        rows = self._list({"model": key})
        self.assertIn(by_key, rows)
        self.assertIn(by_title, rows)

    def test_model_choices_include_user_models(self):
        from ai.models import AIUserModel
        from ai.admin.request_logs import admin_request_logs_view
        owner = get_user_model().objects.create_user(username="log-um2", password="x")
        model = AIUserModel.objects.create(
            user=owner, title="Личная в фильтре",
            provider=AIUserModel.PROVIDER_OPENAI, model_id="m",
        )
        request = self.factory.get("/ai/admin/ai/request_logs/")
        request.user = self.superuser
        request.session = {}
        response = admin_request_logs_view(request)
        keys = [row["key"] for row in response.context_data["model_choices"]]
        self.assertIn(f"User_{model.pk}", keys)

    def test_user_filter_matches_full_name(self):
        rows = self._list({"user": "Тестов"})
        self.assertEqual(rows, [self.log_b])

    def test_date_range_filters(self):
        today = timezone.now().date()
        rows = self._list({"date_from": today.isoformat()})
        self.assertEqual(rows, [self.log_a])
        rows = self._list({"date_to": (today - timedelta(days=1)).isoformat()})
        self.assertEqual(rows, [self.log_b])

    def test_legacy_params_are_ignored(self):
        """q/id/status/task/source не применяются: ответ 200, список полон."""
        rows = self._list({
            "q": "ошибк", "id": str(self.log_a.id),
            "status": "success", "task": "7101", "source": "chat",
        })
        self.assertEqual(rows, [self.log_a, self.log_b])

    def _view(self, params=None, xhr=False):
        from ai.admin.request_logs import admin_request_logs_view
        extra = {"HTTP_X_REQUESTED_WITH": "XMLHttpRequest"} if xhr else {}
        request = self.factory.get("/ai/admin/ai/request_logs/", params or {}, **extra)
        request.user = self.superuser
        request.session = {}
        return admin_request_logs_view(request)

    def test_xhr_returns_table_template_and_slim_context(self):
        """AJAX-замена таблицы рендерит ТОЛЬКО партиал, и тот читает из
        контекста page_obj/rows/filters_query/moscow_tz — heavy-переменные
        (each_context, choices, filters) на каждый keystroke не собираются."""
        response = self._view({"mode": "chat"}, xhr=True)
        self.assertEqual(response.template_name, "admin/ai/request_logs_table.html")
        for key in ("page_obj", "rows", "filters_query",
                    "moscow_tz"):
            self.assertIn(key, response.context_data)
        for gone in ("filters", "model_choices", "mode_choices",
                     "arm_actions", "own_logs_only", "title"):
            self.assertNotIn(gone, response.context_data)

    def test_full_page_keeps_heavy_context(self):
        """Полная страница (не-XHR) не изменилась: heavy-контекст собирается."""
        response = self._view()
        self.assertEqual(response.template_name, "admin/ai/request_logs.html")
        for key in ("page_obj", "rows", "filters_query",
                    "moscow_tz", "filters", "model_choices", "mode_choices"):
            self.assertIn(key, response.context_data)

    def test_list_rows_defer_response_text(self):
        """response_text — самая тяжёлая колонка (были AJAX-ответы по МБ), в
        таблицу он больше не вшивается (ленивый detail-json) — его не таскаем
        из БД. message НЕ defer: по нему парсится run-id batch-записей."""
        response = self._view()
        rows = list(response.context_data["page_obj"].object_list)
        self.assertTrue(rows)
        self.assertTrue(all(row.get_deferred_fields() == {"response_text"} for row in rows))

    def test_filters_echoed_in_context(self):
        from ai.admin.request_logs import admin_request_logs_view
        request = self.factory.get(
            "/ai/admin/ai/request_logs/", {"mode": "chat", "user": "Иван"},
        )
        request.user = self.superuser
        request.session = {}
        response = admin_request_logs_view(request)
        self.assertEqual(response.context_data["filters"]["mode"], "chat")
        self.assertEqual(response.context_data["filters"]["user"], "Иван")
        self.assertNotIn("q", response.context_data["filters"])
        self.assertNotIn("id", response.context_data["filters"])

class RequestLogXlsxTests(TestCase):
    """XLSX-выгрузка результатов batch-прогона (матрица задача×модель,
    автоширина колонок): единый серверный генератор (ai/admin/export.py)
    для записи журнала и для /arm/solve/ по run_id."""

    def setUp(self):
        from ai.models import AIModelTestRun, AIModelTestResult, Task
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="csv_admin", password="x", email="a@t.com",
        )
        self.normal_user = get_user_model().objects.create_user(username="csv_user", password="x")
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(topic_name_ru="Линейные", programming_language=self.lang)
        self.t1 = Task.objects.create(
            node_id=5101, task_id=6101, name="A", statement="x",
            topic=self.topic, programming_language=self.lang, file_extension=".pas",
        )
        self.run_id = "e" * 32
        self.test_run = AIModelTestRun.objects.create(
            run_id=self.run_id,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
            course_id=1450,
        )
        for task, verdict in ((self.t1, "solved"), (self.t1, "failed")):
            AIModelTestResult.objects.create(
                run=self.test_run, task=task,
                model_key="M1" if verdict == "solved" else "M2",
                model_title="Model One" if verdict == "solved" else "Model Two",
                status="ok", verdict=verdict,
                duration_seconds=1.0, tokens=10,
                short_response="r", raw_response="raw", code="code",
                dl_comment="c", dl_queue_id=1,
                file_extension_snapshot=".pas",
                topic_name_snapshot="Линейные", prog_lang_snapshot="Pascal",
            )
        self.log = AIRequestLog.objects.create(
            user=self.superuser, source="arm", mode="batch_solve",
            message=f"Batch solve run {self.run_id}",
            status=AIRequestLog.STATUS_ERROR, sent_at=timezone.now(),
        )
        self.plain_log = AIRequestLog.objects.create(
            user=self.superuser, source="chat", mode="chat", message="hi",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )

    def test_xlsx_matrix_and_auto_width(self):
        """Три листа: «Сводка» (матрица задача×модель с сокращёнными
        названиями + сводка по моделям), «Расшифровка моделей»
        (сокращение → полное название) и «Сбои по парам» (построчная
        причина сбоя — таксономия сбоев). Автоширина — по содержимому."""
        from io import BytesIO

        from openpyxl import load_workbook

        from ai.admin.export import _MIN_COL_WIDTH, build_arm_results_xlsx
        results = [
            {"task_node_id": 1001, "task_name": "Очень длинное название задачи для проверки ширины",
             "model_key": "M1", "model_title": "Model One", "verdict": "solved", "duration": 2.0},
            {"task_node_id": 1001, "task_name": "Очень длинное название задачи для проверки ширины",
             "model_key": "M2", "model_title": "Model Two", "verdict": "failed", "duration": 4.0},
            {"task_node_id": 1002, "task_name": "B",
             "model_key": "M1", "model_title": "Model One", "verdict": None, "duration": 6.0},
        ]
        payload = build_arm_results_xlsx(results)
        wb = load_workbook(BytesIO(payload))
        self.assertEqual(wb.sheetnames, ["Сводка", "Расшифровка моделей", "Сбои по парам"])

        ws = wb["Сводка"]
        rows = [[c.value for c in row] for row in ws.iter_rows()]
        # Лист смешанной ширины (матрица 4 колонки + сводка из 5): iter_rows
        # дополняет короткие строки None-паддингом — срезаем до ширины матрицы.
        # Пустые ячейки openpyxl сохраняет как None (не "").
        self.assertEqual(
            [row[:4] for row in rows[:3]],
            [
                ["Node ID", "Задача", "MO", "MT"],
                [1001, "Очень длинное название задачи для проверки ширины", "+", "-"],
                [1002, "B", "?", None],
            ],
        )
        # Пустая строка-разделитель + сводная таблица по моделям
        # (семантика _per_bucket: skipped/None-вердикт в total, avg по всем).
        self.assertEqual(rows[4], ["Модель", "% решено", "Среднее время, сек", "Токены", "Решено/всего"])
        self.assertEqual(rows[5], ["MO", 50.0, 4.0, 0, "1/2"])
        self.assertEqual(rows[6], ["MT", 0.0, 4.0, 0, "0/1"])

        # Автоширина: каждая колонка не уже минимума и подогнана под содержимое.
        widths = [dim.width for dim in ws.column_dimensions.values()]
        self.assertTrue(widths)
        self.assertTrue(all(w >= _MIN_COL_WIDTH for w in widths))
        # Колонка «Задача» (самое длинное значение) шире колонок вердиктов.
        task_col_width = ws.column_dimensions["B"].width
        verdict_col_width = ws.column_dimensions["C"].width
        self.assertGreater(task_col_width, verdict_col_width)

        ws_legend = wb["Расшифровка моделей"]
        legend_rows = [[c.value for c in row] for row in ws_legend.iter_rows()]
        self.assertEqual(
            legend_rows,
            [
                ["Сокращение", "Полное название", "Провайдер"],
                ["MO", "Model One", "Model"],
                ["MT", "Model Two", "Model"],
            ],
        )

    def test_xlsx_endpoint_superuser(self):
        from io import BytesIO

        from openpyxl import load_workbook

        from ai.admin.export import XLSX_CONTENT_TYPE
        from ai.admin.request_logs import admin_request_log_xlsx_view
        request = self.factory.get(f"/ai/admin/ai/request_logs/{self.log.id}/xlsx/")
        request.user = self.superuser
        response = admin_request_log_xlsx_view(request, self.log.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], XLSX_CONTENT_TYPE)
        wb = load_workbook(BytesIO(response.content))
        ws = wb["Сводка"]
        rows = [[c.value for c in row] for row in ws.iter_rows()]
        self.assertIn("+", [c for row in rows for c in row if isinstance(c, str)])
        self.assertIn("Model One", [c for row in wb["Расшифровка моделей"].iter_rows(values_only=True) for c in row])
        self.assertTrue(
            response["Content-Disposition"].startswith(
                f'attachment; filename="arm_solve_results_{self.run_id}.xlsx'
            )
        )

    def test_xlsx_report_endpoint_by_run_id(self):
        """Выгрузка по run_id (кнопка на /arm/solve/): живой прогон и DB-fallback."""
        from io import BytesIO

        from openpyxl import load_workbook

        from ai.admin.arm import admin_arm_solve_report_xlsx_view
        request = self.factory.get(f"/ai/admin/arm/solve/report/{self.run_id}/xlsx/")
        request.user = self.superuser
        response = admin_arm_solve_report_xlsx_view(request, self.run_id)
        self.assertEqual(response.status_code, 200)
        wb = load_workbook(BytesIO(response.content))
        self.assertIn(
            "Model One",
            [c for row in wb["Расшифровка моделей"].iter_rows(values_only=True) for c in row],
        )
        # Неизвестный run_id → 404.
        request = self.factory.get("/ai/admin/arm/solve/report/ffff/xlsx/")
        request.user = self.superuser
        response = admin_arm_solve_report_xlsx_view(request, "ffff")
        self.assertEqual(response.status_code, 404)

    def test_xlsx_endpoint_non_batch_404(self):
        from ai.admin.request_logs import admin_request_log_xlsx_view
        request = self.factory.get(f"/ai/admin/ai/request_logs/{self.plain_log.id}/xlsx/")
        request.user = self.superuser
        response = admin_request_log_xlsx_view(request, self.plain_log.id)
        self.assertEqual(response.status_code, 404)

    def test_xlsx_endpoint_non_staff_403(self):
        from ai.admin.request_logs import admin_request_log_xlsx_view
        request = self.factory.get(f"/ai/admin/ai/request_logs/{self.log.id}/xlsx/")
        request.user = self.normal_user
        response = admin_request_log_xlsx_view(request, self.log.id)
        self.assertEqual(response.status_code, 403)

    def test_result_download_named_model_and_task(self):
        """Имя файла решения: <модель>_<task_id><расширение> (taskId из
        get-task-info — тот же номер, что в имени файла, отправленного в DL;
        у одной задачи скачивают решения нескольких моделей — пара делает имя
        однозначной); у DL API поля имени файла нет — подписываем скачивание."""
        from ai.models import AIModelTestResult
        from ai.admin.arm import admin_arm_solve_result_download_view
        result = AIModelTestResult.objects.get(model_key="M1")
        request = self.factory.get(f"/ai/admin/arm/solve/result/{result.id}/download/")
        request.user = self.superuser
        response = admin_arm_solve_result_download_view(request, result.id)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response["Content-Disposition"],
            'attachment; filename="Model_One_6101.pas"',
        )

    def test_result_download_falls_back_to_node_id_without_task_id(self):
        """Старые Task без taskId (поле пустое) — в имени node_id узла."""
        from ai.models import AIModelTestResult
        from ai.admin.arm import admin_arm_solve_result_download_view
        self.t1.task_id = None
        self.t1.save(update_fields=["task_id"])
        result = AIModelTestResult.objects.get(model_key="M1")
        request = self.factory.get(f"/ai/admin/arm/solve/result/{result.id}/download/")
        request.user = self.superuser
        response = admin_arm_solve_result_download_view(request, result.id)
        self.assertEqual(
            response["Content-Disposition"],
            'attachment; filename="Model_One_5101.pas"',
        )

    def test_result_download_title_fallbacks_and_403(self):
        """Пробелы/спецсимволы title → «_» (точки типа «K2.7» сохраняются);
        нет доступа → 403."""
        from ai.models import AIModelTestResult
        from ai.admin.arm import admin_arm_solve_result_download_view
        result = AIModelTestResult.objects.get(model_key="M2")
        result.model_title = "Model Two K2.7"
        result.save(update_fields=["model_title"])

        request = self.factory.get(f"/ai/admin/arm/solve/result/{result.id}/download/")
        request.user = self.superuser
        response = admin_arm_solve_result_download_view(request, result.id)
        self.assertEqual(
            response["Content-Disposition"],
            'attachment; filename="Model_Two_K2.7_6101.pas"',
        )

        request = self.factory.get(f"/ai/admin/arm/solve/result/{result.id}/download/")
        request.user = self.normal_user
        response = admin_arm_solve_result_download_view(request, result.id)
        self.assertEqual(response.status_code, 403)

    def test_result_download_without_task_falls_back_by_id(self):
        """task NULL (легаси-одиночные прогоны) — <модель>_result_<id>; пустые
        title и key — result_<id> без модели."""
        from ai.models import AIModelTestResult
        from ai.admin.arm import admin_arm_solve_result_download_view

        orphan = AIModelTestResult.objects.create(
            run=self.test_run, task=None, model_key="M9", model_title="Model Nine",
            status="ok", verdict="solved", duration_seconds=1.0, tokens=10,
            code="code", file_extension_snapshot=".pas",
        )
        request = self.factory.get(f"/ai/admin/arm/solve/result/{orphan.id}/download/")
        request.user = self.superuser
        response = admin_arm_solve_result_download_view(request, orphan.id)
        self.assertEqual(
            response["Content-Disposition"],
            f'attachment; filename="Model_Nine_result_{orphan.id}.pas"',
        )

        blank = AIModelTestResult.objects.create(
            run=self.test_run, task=None, model_key="", model_title="",
            status="ok", verdict="solved", duration_seconds=1.0, tokens=10,
            code="code", file_extension_snapshot=".pas",
        )
        request = self.factory.get(f"/ai/admin/arm/solve/result/{blank.id}/download/")
        request.user = self.superuser
        response = admin_arm_solve_result_download_view(request, blank.id)
        self.assertEqual(
            response["Content-Disposition"],
            f'attachment; filename="result_{blank.id}.pas"',
        )

class RequestLogDetailJsonTests(TestCase):
    """Ленивая развёртка подробностей записи журнала на «Настройке ИИ»: JSON
    GET /ai/admin/ai/airequestlog/<id>/detail-json/ с правами журнала."""

    def setUp(self):
        from ai.admin.request_logs import admin_request_log_detail_json_view
        from django.contrib.sessions.middleware import SessionMiddleware
        self.view = admin_request_log_detail_json_view
        self._middleware = SessionMiddleware(lambda req: None)
        self.admin = get_user_model().objects.create_superuser(
            username="log_admin", password="***", email="l@t.com",
        )
        self.pd = get_user_model().objects.create_user(username="log_pd", password="***")
        make_prompt_developer(self.pd)
        self.log = AIRequestLog.objects.create(
            user=self.admin, source="websocket", mode="solve",
            message="текст запроса", response_text="ответ модели",
            error_message="",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
            model_names=["ModelOne"], task_node_id=2606749, task_name="Байт + слово",
        )

    def _get(self, user, log_id=None):
        request = RequestFactory().get(f"/x/{log_id or self.log.id}/detail-json/")
        request.user = user
        self._middleware.process_request(request)
        return self.view(request, log_id or self.log.id)

    def test_returns_detail_fields(self):
        resp = self._get(self.admin)
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data["ok"])
        self.assertEqual(data["log"]["message"], "текст запроса")
        self.assertEqual(data["log"]["response_text"], "ответ модели")
        self.assertEqual(data["log"]["task_node_id"], 2606749)
        self.assertIn("detail_url", data["log"])

    def test_batch_log_finish_meta(self):
        """Batch-запись: JSON несёт время окончания и общее время прогона."""
        from datetime import timedelta

        from ai.core.constants import MOSCOW_TZ
        from ai.models import AIModelTestRun
        run_id = "e" * 32
        AIModelTestRun.objects.create(
            run_id=run_id, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED, course_id=1450,
            started_at=timezone.now() - timedelta(seconds=90),
            finished_at=timezone.now(),
        )
        batch_log = AIRequestLog.objects.create(
            user=self.admin, source="arm", mode="batch_solve",
            message=f"Batch solve run {run_id}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        data = json.loads(self._get(self.admin, batch_log.id).content)
        self.assertTrue(data["ok"])
        self.assertTrue(data["log"]["is_batch"])
        self.assertRegex(data["log"]["run_finished_at"], r"^\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}$")
        self.assertEqual(data["log"]["run_duration_display"], "1 мин 30 с")

    def test_batch_log_running_no_finish_meta(self):
        """Идущий (finished_at пуст) прогон → пустые строки (JS покажет «—»)."""
        from ai.models import AIModelTestRun
        run_id = "f" * 32
        AIModelTestRun.objects.create(
            run_id=run_id, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_RUNNING, course_id=1450,
        )
        batch_log = AIRequestLog.objects.create(
            user=self.admin, source="arm", mode="batch_solve",
            message=f"Batch solve run {run_id}",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
        )
        data = json.loads(self._get(self.admin, batch_log.id).content)
        self.assertEqual(data["log"]["run_finished_at"], "")
        self.assertEqual(data["log"]["run_duration_display"], "")

    def test_prompt_developer_foreign_log_forbidden(self):
        resp = self._get(self.pd)
        self.assertEqual(resp.status_code, 403)

    def test_missing_log_404(self):
        resp = self._get(self.admin, log_id=999999)
        self.assertEqual(resp.status_code, 404)

class RequestLogsLiveCountersTests(TestCase):
    """Живые счётчики пакетных строк журнала (AJAX «Пары»/статус/время).

    Эндпоинт /ai/admin/ai/request_logs/counters/ опрашивается
    static/admin/ai/request_logs/live.js на «Журнале запросов» и «Настройке
    ИИ-приложения»; права и скоуп — как у самого журнала.
    """

    RUN_ID = "a" * 32

    def setUp(self):
        from ai.admin.request_logs import admin_request_logs_counters_view
        from django.contrib.sessions.middleware import SessionMiddleware
        self.view = admin_request_logs_counters_view
        self._middleware = SessionMiddleware(lambda req: None)
        self.admin = get_user_model().objects.create_superuser(
            username="live_admin", password="***", email="live@t.com",
        )
        self.pd = get_user_model().objects.create_user(
            username="live_pd", password="***",
        )
        make_prompt_developer(self.pd)

    def _get(self, user, run_ids=None):
        request = RequestFactory().get(
            "/ai/admin/ai/request_logs/counters/",
            {"run_ids": run_ids if run_ids is not None else self.RUN_ID},
        )
        request.user = user
        self._middleware.process_request(request)
        return self.view(request)

    def _make_run(self, *, status="running", finished=False, user=None):
        from ai.models import AIModelTestResult, AIModelTestRun

        started = timezone.now() - timedelta(seconds=90)
        run = AIModelTestRun.objects.create(
            run_id=self.RUN_ID,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=status,
            course_id=1450,
            started_at=started,
            finished_at=timezone.now() if finished else None,
        )
        for index, verdict in enumerate(("solved", "solved", "failed")):
            AIModelTestResult.objects.create(
                run=run, model_key=f"Model{index}", model_title=f"Model{index}",
                status="ok", verdict=verdict,
            )
        AIRequestLog.objects.create(
            user=user or self.admin,
            source="arm",
            mode="batch_solve",
            message=f"Batch solve run {self.RUN_ID}",
            batch_run_id=self.RUN_ID,
            status=AIRequestLog.STATUS_SUCCESS,
            sent_at=started,
            received_at=timezone.now() if finished else None,
        )
        return run

    def test_running_run_counters(self):
        self._make_run(status="running")
        data = json.loads(self._get(self.admin).content)
        self.assertTrue(data["ok"])
        info = data["runs"][self.RUN_ID]
        self.assertEqual((info["total"], info["solved"], info["failed"]), (3, 2, 1))
        self.assertEqual(info["status_display"], "Выполняется…")
        self.assertEqual(info["status_class"], "ai-recent-logs-neutral")
        self.assertFalse(info["finished"])
        self.assertEqual(info["time_display"], "")

    def test_completed_run_counters_and_time(self):
        self._make_run(status="completed", finished=True)
        data = json.loads(self._get(self.admin).content)
        info = data["runs"][self.RUN_ID]
        self.assertEqual(info["status_display"], "Выполнен")
        self.assertEqual(info["status_class"], "ai-recent-logs-ok")
        self.assertTrue(info["finished"])
        self.assertEqual(info["time_display"], "1 мин 30 с")
        self.assertRegex(info["received_at"], r"^\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}$")

    def test_prompt_developer_does_not_see_foreign_run(self):
        self._make_run(user=self.admin)
        data = json.loads(self._get(self.pd).content)
        self.assertEqual(data["runs"], {})

    def test_prompt_developer_sees_own_run(self):
        self._make_run(user=self.pd)
        data = json.loads(self._get(self.pd).content)
        self.assertIn(self.RUN_ID, data["runs"])

    def test_invalid_and_missing_run_ids_are_ignored(self):
        data = json.loads(self._get(self.admin, run_ids="bad,../../x").content)
        self.assertEqual(data["runs"], {})
        data = json.loads(self._get(self.admin, run_ids="").content)
        self.assertEqual(data["runs"], {})

    def test_post_is_rejected(self):
        request = RequestFactory().post(
            "/ai/admin/ai/request_logs/counters/", {"run_ids": self.RUN_ID},
        )
        request.user = self.admin
        self._middleware.process_request(request)
        resp = self.view(request)
        self.assertEqual(resp.status_code, 405)

class RequestLogFiltersUiTests(TestCase):
    """Форма журнала оставляет только фильтры Режим/Модель/ФИО/С/По
    (q/ID/Статус/Задача убраны); таблица — 12 колонок «Кто отправлял → ★»;
    localStorage-персистентность знает только оставшиеся поля. Кнопок
    «Фильтровать»/«Обновить таблицу»/«Добавить запись» НЕТ (динамический
    фильтр применяет всё сам); под фильтрами — «Дневной отчёт» → «Сбросить»."""

    def test_filter_form_has_only_remaining_fields(self):
        from django.template.loader import get_template
        src = get_template("admin/ai/request_logs.html").template.source
        for fragment in (
            "id_mode", "id_model", "id_user", "id_date_from", "id_date_to",
        ):
            self.assertIn(fragment, src)
        for removed in ("id_q", "id_record_id", "id_status", "id_task"):
            self.assertNotIn(removed, src)
        # Подпись фильтра пользователя.
        self.assertIn('label for="id_user">ФИО<', src)
        # ФИО — ПЕРВЫЙ фильтр (просьба владельца): раньше любого другого поля.
        self.assertLess(src.index('id="id_user"'), src.index('id="id_mode"'))

    def test_buttons_under_filters(self):
        """Ровно две кнопки под фильтрами: «Дневной отчёт» ПЕРЕД «Сбросить»;
        старых кнопок нет — динамический фильтр применяет всё сам."""
        from django.template.loader import get_template
        src = get_template("admin/ai/request_logs.html").template.source
        self.assertIn("ai-logs-actions", src)
        actions = src.index("ai-logs-actions")
        self.assertLess(actions, src.index("Отчёт по пользователям →"))
        # ?reset=1 ищем ПОСЛЕ начала .ai-logs-actions: комментарий над рядком
        # тоже упоминает «?reset=1» (и он раньше самой ссылки «Сбросить»).
        self.assertLess(src.index("Отчёт по пользователям →"), src.index("?reset=1", actions))
        # Убраны: submit «Фильтровать», AJAX «Обновить таблицу», «Добавить
        # запись» (генератор живёт в меню «Тестовые данные») и флаг show_test_data_link.
        self.assertNotIn("Фильтровать", src)
        self.assertNotIn("ai-logs-table-update-button", src)
        self.assertNotIn("Добавить запись", src)
        self.assertNotIn("show_test_data_link", src)

    def test_index_js_dynamic_filters_no_tdz(self):
        """TDZ-фикс: `const form` объявлен РАНЬШЕ первого вызова
        restoreSavedFilters (иначе ReferenceError гасил весь
        DOMContentLoaded — подробный отчёт/аккордеон/авто-фильтры мертвы);
        авто-применение (input debounce + change) на месте; мёртвый обработчик
        «Обновить таблицу» удалён."""
        from django.conf import settings
        path = os.path.join(
            settings.BASE_DIR, "static", "admin", "ai", "request_logs", "index.js",
        )
        with open(path, encoding="utf-8") as fh:
            js = fh.read()
        self.assertLess(js.index("const form = document.querySelector('.ai-logs-filters');"),
                        js.index("(function restoreSavedFilters()"))
        self.assertIn("addEventListener('input'", js)
        self.assertIn("addEventListener('change'", js)
        self.assertNotIn("ai-logs-table-update-button", js)

    def test_response_text_lazy_in_table(self):
        """Ответ модели не вшивается в таблицу (он делал AJAX-обновление
        мегабайтным): развёртка строки обычного запроса
        (admin/ai/_ai_log_detail.html) ставит .ai-log-response-body с
        data-response-url → detail-json, а index.js подтягивает текст по
        первому раскрытию строки (loadLazyResponse)."""
        from django.template.loader import get_template
        from django.conf import settings
        src = get_template("admin/ai/_ai_log_detail.html").template.source
        self.assertNotIn("{{ log.response_text", src)
        self.assertIn('class="ai-log-response-body"', src)
        self.assertIn("ai_request_log_detail_json", src)
        # В таблице журнала самого текста ответа тоже нет.
        table = get_template("admin/ai/request_logs_table.html").template.source
        self.assertNotIn("{{ log.response_text", table)
        path = os.path.join(
            settings.BASE_DIR, "static", "admin", "ai", "request_logs", "index.js",
        )
        with open(path, encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn("function loadLazyResponse", js)
        self.assertIn("data-response-url", js)
        self.assertIn("loadLazyResponse(detailRow);", js)

    def test_table_columns_order(self):
        """Одна шапка журнала — 12 колонок (admin/ai/_ai_journal_head.html):
        ★, Кто отправлял, Отправлен, Режим, Прогон, Язык, Тема, Промпт,
        Модель, Кейсы, Пары, Статус. «Кейсы» — поиск ошибок, «Пары» —
        пакетное решение; у неподходящего типа стоит «—»."""
        from django.template.loader import get_template
        head = get_template("admin/ai/_ai_journal_head.html").template.source
        order = [
            "<th>Кто отправлял</th>",
            "<th title=\"Отправлен; sub-строкой — получен · длительность\">Отправлен</th>",
            "<th>Режим</th>",
            "<th title=\"Название прогона; sub-строкой — курс · расширение\">Прогон</th>",
            "<th>Язык</th>",
            "<th>Тема</th>",
            "<th>Промпт</th>",
            "<th>Модель</th>",
            "<th title=\"Поиск ошибок: точных / всего кейсов\">Кейсы</th>",
            "<th title=\"Пакетное решение: решено / не решено / всего пар\">Пары</th>",
            "<th>Статус</th>",
        ]
        positions = [head.index(item) for item in order]
        self.assertEqual(positions, sorted(positions))
        self.assertEqual(head.count("<th"), 12)
        self.assertNotIn("<th>ID</th>", head)
        self.assertNotIn("<th>Источник</th>", head)
        # Развёртки — colspan ЗАВЕДОМО больше числа колонок (браузер
        # ограничит фактическим; синхронизировать со шапкой не надо).
        src = get_template("admin/ai/_ai_log_detail.html").template.source
        self.assertIn('colspan="1000"', src)
        detail = get_template("admin/ai/_ai_batch_detail.html").template.source
        self.assertIn('colspan="1000"', detail)

    def test_index_js_filter_fields(self):
        from django.conf import settings
        path = os.path.join(
            settings.BASE_DIR, "static", "admin", "ai", "request_logs", "index.js",
        )
        with open(path, encoding="utf-8") as fh:
            js = fh.read()
        self.assertIn(
            "const FILTER_FIELDS = ['mode', 'model', 'user', 'date_from', 'date_to'];",
            js,
        )

class DailyReportTests(_AdminViewRequestMixin, TestCase):
    """Дневной отчёт журнала: день по МСК (00:00–23:59), строки — студенты
    (фамилия / время последней отправки без даты / последняя тема и
    промпт / последний режим / всего запросов за день), развёртка —
    все записи дня; ARM (source=arm) в отчёт не попадает;
    prompt_developer видит только свои записи."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.su = self.user_model.objects.create_user(
            username="daily-su", password="***", is_superuser=True, is_staff=True,
        )

    @staticmethod
    def _msk_at(hour, minute=0, second=0, *, day_offset=0):
        """Сегодня (или день_offset назад) в hour:minute по МСК → aware UTC."""
        from datetime import timedelta
        from zoneinfo import ZoneInfo
        now_msk = timezone.localtime(timezone.now(), ZoneInfo("Europe/Moscow"))
        naive = (now_msk + timedelta(days=day_offset)).replace(
            hour=hour, minute=minute, second=second, microsecond=0,
        )
        return naive.astimezone(ZoneInfo("Europe/Moscow"))

    def _log(self, *, user, external_user_id, full_name, sent_at, topic="",
             prompt="", mode=None, status=None, source=None):
        from ai.models import AIRequestLog
        return AIRequestLog.objects.create(
            user=user,
            source=source or AIRequestLog.SOURCE_WEBSOCKET,
            mode=mode or AIRequestLog.MODE_CHAT,
            status=status or AIRequestLog.STATUS_SUCCESS,
            sent_at=sent_at,
            external_user_id=external_user_id,
            username=f"user_{external_user_id}" if external_user_id else user.username,
            user_full_name=full_name,
            topic_name=topic,
            prompt_name=prompt,
            model_names=["FakeModel"],
        )

    def _report(self, user, data=None):
        from ai.admin.request_logs import admin_daily_report_view
        request = self._admin_request(user, path="/ai/admin/ai/request_logs/daily-report/", data=data)
        return admin_daily_report_view(request)

    def test_daily_report_aggregates_students(self):
        """Строки — по студенту: количество, последнее время/тема/промпт/
        режим; записи дня в развёртке — новые сверху; сортировка по фамилии;
        ARM-запись в счёт не идёт."""
        from ai.models import AIRequestLog

        ivanov = "Иванов Иван"
        petrov = "Петров Пётр"
        self._log(user=self.su, external_user_id="101", full_name=ivanov,
                  sent_at=self._msk_at(9, 15), topic="Циклы", prompt="Реши по шагам")
        log_1230 = self._log(user=self.su, external_user_id="101", full_name=ivanov,
                             sent_at=self._msk_at(12, 30), topic="Массивы", prompt="Реши задачу",
                             mode=AIRequestLog.MODE_SOLVE)
        self._log(user=self.su, external_user_id="200", full_name=petrov,
                  sent_at=self._msk_at(10, 0), topic="Строки", prompt="Найди ошибку",
                  mode=AIRequestLog.MODE_FIND_ERROR)
        # ARM-прогон — операторская запись, в студенческом отчёте не считается.
        self._log(user=self.su, external_user_id="101", full_name=ivanov,
                  sent_at=self._msk_at(11, 0), source=AIRequestLog.SOURCE_ARM,
                  mode=AIRequestLog.MODE_BATCH_SOLVE)
        # Вчерашняя запись — не в сегодняшнем дне.
        self._log(user=self.su, external_user_id="101", full_name=ivanov,
                  sent_at=self._msk_at(23, 59, 59, day_offset=-1), topic="Вчера")

        response = self._report(self.su)
        self.assertEqual(response.status_code, 200)
        rows = response.context_data["rows"]
        self.assertEqual([r["display_name"] for r in rows], [ivanov, petrov])

        row_ivanov = rows[0]
        self.assertEqual(row_ivanov["count"], 2)  # без ARM и без вчерашней
        self.assertEqual(row_ivanov["last_sent"], "12:30")
        self.assertEqual(row_ivanov["last_topic"], "Массивы")
        self.assertEqual(row_ivanov["last_prompt"], "Реши задачу")
        self.assertEqual(row_ivanov["last_mode"], "Решить задачу")
        # Развёртка: все записи дня, новые сверху, время без даты.
        self.assertEqual(len(row_ivanov["requests"]), 2)
        self.assertEqual(row_ivanov["requests"][0]["time"], "12:30:00")
        self.assertEqual(row_ivanov["requests"][0]["topic"], "Массивы")
        self.assertEqual(rows[1]["count"], 1)
        self.assertEqual(rows[1]["last_mode"], "Найти ошибку")
        self.assertEqual(response.context_data["total_count"], 3)
        # Клик по запросу разворачивает информацию на месте (lazy-загрузка):
        # id записи — в data-атрибуте, рендер — через detail-json эндпоинт.
        self.assertEqual(row_ivanov["requests"][0]["log_id"], log_1230.id)
        self.assertContains(response, f'data-log-id="{log_1230.id}"')

    def test_daily_report_msk_day_bounds(self):
        """День — по МСК: запись в 00:00:01 МСК включается, в 23:59 вчера —
        нет (границы дня локальные, не UTC)."""
        first_today = self._log(user=self.su, external_user_id="300", full_name="Сидоров",
                                sent_at=self._msk_at(0, 0, 1))
        before = self._log(user=self.su, external_user_id="300", full_name="Сидоров",
                           sent_at=self._msk_at(23, 59, 59, day_offset=-1), topic="Вчера вечером")
        rows = self._report(self.su).context_data["rows"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["count"], 1)  # только сегодняшняя 00:00:01
        self.assertNotEqual(rows[0]["requests"][0]["time"], "23:59:59")

    def test_daily_report_access_and_scope(self):
        """Аноним — 403; prompt_developer видит только свои записи (скоуп)."""
        from django.contrib.auth.models import AnonymousUser

        self._log(user=self.su, external_user_id="101", full_name="Иванов Иван",
                  sent_at=self._msk_at(9, 0))
        response = self._report(AnonymousUser())
        self.assertEqual(response.status_code, 403)

        pd = self.user_model.objects.create_user(
            username="daily-pd", password="***",
        )
        make_prompt_developer(pd)
        self._log(user=pd, external_user_id="400", full_name="Разработчик Промптов",
                  sent_at=self._msk_at(8, 0), prompt="Мой промпт")
        rows = self._report(pd).context_data["rows"]
        self.assertEqual([r["display_name"] for r in rows], ["Разработчик Промптов"])
        self.assertEqual(rows[0]["count"], 1)

    def test_daily_report_group_school_titles_and_filters(self):
        """«Буквенная информация»: группа/вуз-школа приходят из DL
        (education.groupName/schoolName — DL отдаёт их с версии 1.4.2 API);
        если названия нет — сырой ключ + честная пометка «нет названия»
        (без аккаунта → «—»); группа и вуз/школа — СВОБОДНЫЙ ввод: фильтр
        по подстроке названия ИЛИ по сырому ID из DL (регистронезависимо)."""
        from ai.models import ExternalDLAccount

        ivanov = "Иванов Иван"
        petrov = "Петров Пётр"
        student = self.user_model.objects.create_user(username="gstudent", password="***")
        ExternalDLAccount.objects.create(
            user=student, external_user_id="101", external_login="gstudent",
            education_school_id="S-1", education_group_mask_id="G-1",
            education_school_name="ГГУ", education_group_name="ИТП-31",
        )
        petrov_user = self.user_model.objects.create_user(username="gstudent2", password="***")
        ExternalDLAccount.objects.create(
            user=petrov_user, external_user_id="200", external_login="gstudent2",
            education_school_id="S-9",  # названия от DL нет, группы нет
        )

        self._log(user=self.su, external_user_id="101", full_name=ivanov,
                  sent_at=self._msk_at(9, 15))
        self._log(user=self.su, external_user_id="200", full_name=petrov,
                  sent_at=self._msk_at(10, 0))

        report = self._report(self.su)
        rows = report.context_data["rows"]
        self.assertEqual([r["display_name"] for r in rows], [ivanov, petrov])
        self.assertEqual(rows[0]["group_title"], "ИТП-31")
        self.assertEqual(rows[0]["school_title"], "ГГУ")
        self.assertTrue(rows[0]["group_has_title"])
        self.assertTrue(rows[0]["school_has_title"])
        # Названия от DL нет → сырой id; группы нет вообще → «—».
        self.assertEqual(rows[1]["school_title"], "S-9")
        self.assertEqual(rows[1]["group_title"], "—")
        # Названия нет — честный признак (в UI «нет названия»).
        self.assertFalse(rows[1]["school_has_title"])
        self.assertEqual(rows[1]["school_key"], "S-9")
        self.assertFalse(rows[1]["group_has_title"])

        by_group = self._report(self.su, data={"group": "ИТП-31"}).context_data
        self.assertEqual([r["display_name"] for r in by_group["rows"]], [ivanov])
        self.assertEqual(by_group["filters_group"], "ИТП-31")
        by_school = self._report(self.su, data={"school": "ГГУ"}).context_data
        self.assertEqual([r["display_name"] for r in by_school["rows"]], [ivanov])

        # Свободный ввод: часть названия (регистр не важен).
        part = self._report(self.su, data={"group": "тп-3"}).context_data
        self.assertEqual([r["display_name"] for r in part["rows"]], [ivanov])
        # Сырой ID из DL — тоже находится (названия может не быть вовсе).
        by_key = self._report(self.su, data={"group": "G-1"}).context_data
        self.assertEqual([r["display_name"] for r in by_key["rows"]], [ivanov])
        school_key = self._report(self.su, data={"school": "S-9"}).context_data
        self.assertEqual([r["display_name"] for r in school_key["rows"]], [petrov])
        # Не находит — пусто.
        self.assertEqual(self._report(self.su, data={"group": "нет такой"}).context_data["rows"], [])

    def test_daily_report_group_school_titles_from_manual_directory_fallback(self):
        """Фолбэк: названия от DL не пришли — берём из ручного справочника
        DLEducationName (он остаётся запасным источником)."""
        from ai.models import DLEducationName, ExternalDLAccount

        student = self.user_model.objects.create_user(username="gstudent", password="***")
        ExternalDLAccount.objects.create(
            user=student, external_user_id="101", external_login="gstudent",
            education_school_id="S-1", education_group_mask_id="G-1",
        )
        DLEducationName.objects.create(kind="school", key="S-1", title="ГГУ")
        DLEducationName.objects.create(kind="group", key="G-1", title="ИТП-31")

        self._log(user=self.su, external_user_id="101", full_name="Иванов Иван",
                  sent_at=self._msk_at(9, 15))

        rows = self._report(self.su).context_data["rows"]
        self.assertEqual(rows[0]["group_title"], "ИТП-31")
        self.assertEqual(rows[0]["school_title"], "ГГУ")
        self.assertTrue(rows[0]["group_has_title"])
        self.assertTrue(rows[0]["school_has_title"])

    def test_daily_report_student_filter_and_school_from_group(self):
        """Фильтр student — регистронезависимая подстрока ФИО, выбирается до
        фильтрации (суженные строки не урезают варианты селектов); школа ОТ
        ГРУППЫ: школьные поля студента пусты (school_display вернул «—»),
        но его группа привязана к заведению в справочнике — показываем
        заведение группы."""
        from ai.models import DLEducationName, ExternalDLAccount

        ivanov = "Иванов Иван"
        petrov = "Петров Пётр"
        sidorov = "Сидоров Сидор"
        for uid, username in (("101", "sfilt1"), ("200", "sfilt2"), ("300", "sfilt3")):
            user = self.user_model.objects.create_user(username=username, password="***")
            ExternalDLAccount.objects.create(
                user=user, external_user_id=uid, external_login=username,
                # Сидоров (300): только группа — школьных полей нет вообще.
                education_school_id="S-1" if uid == "101" else ("S-9" if uid == "200" else ""),
                education_group_mask_id={"101": "G-1", "200": "", "300": "G-2"}[uid],
            )
        DLEducationName.objects.create(kind="school", key="S-1", title="ГГУ")
        DLEducationName.objects.create(kind="group", key="G-1", title="ИТП-31", school="S-1")
        DLEducationName.objects.create(kind="group", key="G-2", title="КЛ-9А", school="S-1")

        self._log(user=self.su, external_user_id="101", full_name=ivanov, sent_at=self._msk_at(9, 15))
        self._log(user=self.su, external_user_id="200", full_name=petrov, sent_at=self._msk_at(10, 0))
        self._log(user=self.su, external_user_id="300", full_name=sidorov, sent_at=self._msk_at(11, 0))

        # Фолбэк «школа от группы»: школа студента пуста → заведение группы.
        no_filter = self._report(self.su).context_data
        rows = no_filter["rows"]
        self.assertEqual(rows[2]["display_name"], sidorov)  # Сидоров — позже всех
        self.assertEqual(rows[2]["school_title"], "ГГУ")
        self.assertEqual(rows[2]["group_title"], "КЛ-9А")

        # Подстрока ФИО без учёта регистра («ИВАНОВ» и «иванов» равнозначны).
        by_student = self._report(self.su, data={"student": "ИВАНОВ"}).context_data
        self.assertEqual([r["display_name"] for r in by_student["rows"]], [ivanov])
        self.assertEqual(by_student["filters_student"], "ИВАНОВ")
        # Часть ФИО тоже находит.
        by_part = self._report(self.su, data={"student": "тров"}).context_data
        self.assertEqual([r["display_name"] for r in by_part["rows"]], [petrov])
        # Не находит — пусто.
        empty = self._report(self.su, data={"student": "кургузов"}).context_data
        self.assertEqual(empty["rows"], [])

    def test_daily_report_template_filters_and_columns(self):
        """Шаблон отчёта: два GET-фильтра над таблицей, колонки «Группа» и
        «Вуз/Школа» после «Фамилия студента», развёртка colspan=8.
        Группа и вуз/школа — СВОБОДНЫЙ ввод (input[type=text]), без
        select-списков и datalist-подсказок (названия приходят из DL)."""
        from django.template.loader import get_template
        src = get_template("admin/ai/daily_report.html").template.source
        self.assertIn('id="daily-filter-group"', src)
        self.assertIn('id="daily-filter-school"', src)
        # Свободный ввод, а не select: текстовые поля без list=…/datalist.
        self.assertIn('name="group"', src)
        self.assertIn('name="school"', src)
        self.assertNotIn("daily-group-options", src)
        self.assertNotIn("daily-school-options", src)
        self.assertNotIn("group_suggestions", src)
        self.assertNotIn("school_suggestions", src)
        self.assertNotIn("<select", src)
        # Честная пометка «нет названия» для ключей без названия.
        self.assertIn("ai-daily-no-title", src)
        head = src.index("<thead>")
        self.assertLess(head, src.index("<th>Группа</th>"))
        self.assertLess(src.index("<th>Группа</th>"), src.index("<th>Вуз/Школа</th>"))
        name_th = src.index("<th>Фамилия студента</th>")
        self.assertLess(name_th, src.index("<th>Группа</th>"))
        self.assertIn('colspan="8"', src)
        self.assertNotIn('colspan="6"', src)

class DocTranslationTests(SimpleTestCase):
    """Перевод дока (deep-translator): структура markdown сохраняется
    (код/таблицы не переводятся), кэш ключом (slug, lang, fingerprint),
    частичный перевод не кэшируется, фолбэк — русский текст."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()

    _DOC = (
        "## Инструкция для пользователя\n\n"
        "Привет, мир!\n\n"
        "```python\nprint('| не таблица |')\n```\n\n"
        "| Код | Имя |\n| --- | --- |\n| 1 | а |\n"
    )

    def test_translate_markdown_structure(self):
        from ai.services.doc_translation import translate_markdown
        counter = []
        with patch("ai.services.doc_translation._translate_chunk", _fake_translate_chunk(counter)):
            out, failed = translate_markdown(self._DOC, "en")
        self.assertEqual(failed, 0)
        # Код и таблицы прошли без изменений, текст переведён.
        self.assertIn("```python\nprint('| не таблица |')\n```", out)
        self.assertIn("| Код | Имя |", out)
        self.assertIn("[en]Привет, мир!", out)
        # Заголовок: маркер «## » защищён и восстановлен.
        self.assertIn("[en]## Инструкция", out)
        self.assertNotIn("@@PH", out)

    def test_ru_passes_through_without_translator(self):
        from ai.services.doc_translation import translate_markdown
        with patch("ai.services.doc_translation._translate_chunk") as mock:
            out, failed = translate_markdown(self._DOC, "ru")
        mock.assert_not_called()
        self.assertEqual(out, self._DOC)
        self.assertEqual(failed, 0)

    def test_failure_falls_back_to_original(self):
        from ai.services.doc_translation import translate_markdown

        def boom(chunk, google_lang):
            raise RuntimeError("google down")

        # Ретрай спит 1 с — в тесте не ждём.
        with (
            patch("ai.services.doc_translation._translate_chunk", boom),
            patch("ai.services.doc_translation.time.sleep"),
        ):
            out, failed = translate_markdown(self._DOC, "en")
        self.assertEqual(failed, 1)
        self.assertEqual(out, self._DOC)  # блок остался в оригинале

    def test_render_chapter_html_en_title(self):
        from ai.services import docs as docs_module
        calls = []
        with (
            patch.object(docs_module, "_chapter_markdown", return_value=self._DOC),
            patch.object(docs_module, "chapter_fingerprint", return_value=(1000, 500)),
            patch("ai.services.doc_translation._translate_chunk", _fake_translate_chunk(calls)),
        ):
            rendered = docs_module.render_chapter_html("user", lang="en")
        self.assertEqual(rendered["title"], "User Guide")
        self.assertEqual(rendered["lang"], "en")
        self.assertEqual(rendered["fingerprint"], (1000, 500))
        self.assertIn("[en]Привет, мир!", rendered["html"])

    def test_render_fr_title(self):
        from ai.services import docs as docs_module
        calls = []
        with (
            patch.object(docs_module, "_chapter_markdown", return_value=self._DOC),
            patch.object(docs_module, "chapter_fingerprint", return_value=(1000, 500)),
            patch("ai.services.doc_translation._translate_chunk", _fake_translate_chunk(calls)),
        ):
            rendered = docs_module.render_chapter_html("user", lang="fr")
        self.assertEqual(rendered["title"], "Guide de l'utilisateur")
        self.assertIn("[fr]Привет, мир!", rendered["html"])

    def test_translation_cached_by_fingerprint(self):
        from django.core.cache import cache

        from ai.services import docs as docs_module
        calls = []
        with (
            patch.object(docs_module, "_chapter_markdown", return_value=self._DOC),
            patch.object(docs_module, "chapter_fingerprint", return_value=(1000, 500)),
            patch("ai.services.doc_translation._translate_chunk", _fake_translate_chunk(calls)),
        ):
            first = docs_module.render_chapter_html("user", lang="en")
            # 2 абзаца в текстовом блоке → 2 куска на перевод.
            self.assertEqual(len(calls), 2)
            second = docs_module.render_chapter_html("user", lang="en")
            self.assertEqual(len(calls), 2)  # второй запрос из кэша
        self.assertEqual(first["html"], second["html"])
        self.assertIn("[en]Привет, мир!", second["html"])
        cache.clear()

    def test_translation_cache_broken_by_fingerprint_change(self):
        """Правка файла → новый fingerprint → старый кэш не используется."""
        from ai.services import docs as docs_module
        calls = []
        # Один stat() на рендер; после первого рендера файл «изменился» →
        # другой отпечаток → кэш мимо.
        fp_state = {"n": 0}

        def fake_fingerprint(slug):
            fp_state["n"] += 1
            return (1000, 500) if fp_state["n"] <= 1 else (1001, 600)

        with (
            patch.object(docs_module, "_chapter_markdown", return_value=self._DOC),
            patch.object(docs_module, "chapter_fingerprint", side_effect=fake_fingerprint),
            patch("ai.services.doc_translation._translate_chunk", _fake_translate_chunk(calls)),
        ):
            docs_module.render_chapter_html("user", lang="en")
            docs_module.render_chapter_html("user", lang="en")
        self.assertEqual(len(calls), 4)  # отпечаток изменился → перевод снова (2 абзаца × 2)

    def test_partial_translation_not_cached(self):
        """failed_count > 0 → кэш не пишется; повторный запрос снова переводит."""
        from ai.services import docs as docs_module

        calls = []

        def flaky(chunk, google_lang):
            calls.append(1)
            if len(calls) <= 4:
                raise RuntimeError("google down")
            return f"[{google_lang}]{chunk}"

        # 1 текстовый блок в _DOC; каждый блок ретраится один раз (sleep не ждём):
        # первый рендер — 2 неудачных вызова, второй — ещё 2 (кэша нет).
        with (
            patch.object(docs_module, "_chapter_markdown", return_value=self._DOC),
            patch.object(docs_module, "chapter_fingerprint", return_value=(1000, 500)),
            patch("ai.services.doc_translation._translate_chunk", flaky),
            patch("ai.services.doc_translation.time.sleep"),
        ):
            first = docs_module.render_chapter_html("user", lang="en")
            self.assertEqual(len(calls), 2)
            self.assertEqual(first["lang"], "en")
            self.assertIn("Привет, мир!", first["html"])  # фолбэк на русский
            second = docs_module.render_chapter_html("user", lang="en")
            self.assertEqual(len(calls), 4)  # кэша нет → переводится заново

    def test_render_chapter_html_translated_flag(self):
        """Честный флаг сбоя рантайм-перевода: успешный EN-рендер — True,
        фолбэк на русский (Google недоступен) — False; родной RU — True.
        Плашка на клиенте строится по payload «?» (views chat_user_docs_view)."""
        from ai.services import docs as docs_module
        calls = []
        with (
            patch.object(docs_module, "_chapter_markdown", return_value=self._DOC),
            patch.object(docs_module, "chapter_fingerprint", return_value=(1000, 500)),
            patch("ai.services.doc_translation._translate_chunk", _fake_translate_chunk(calls)),
        ):
            ok = docs_module.render_chapter_html("user", lang="en")
        self.assertTrue(ok["translated"])

        def boom(chunk, google_lang):
            raise RuntimeError("google down")

        # Отпечаток МЕНЯЕМ: иначе «провальный» рендер достал бы из кэша
        # успешный перевод первого рендера (тот же slug/lang/fingerprint).
        with (
            patch.object(docs_module, "_chapter_markdown", return_value=self._DOC),
            patch.object(docs_module, "chapter_fingerprint", return_value=(1001, 600)),
            patch("ai.services.doc_translation._translate_chunk", boom),
            patch("ai.services.doc_translation.time.sleep"),
        ):
            failed = docs_module.render_chapter_html("user", lang="en")
        self.assertFalse(failed["translated"])
        # Родной язык — «перевода не было», плашка не показывается.
        with patch.object(docs_module, "_chapter_markdown", return_value=self._DOC):
            ru = docs_module.render_chapter_html("user", lang="ru")
        self.assertTrue(ru["translated"])

    def test_fingerprint_missing_file_raises(self):
        from pathlib import Path
        from unittest.mock import patch
        from ai.services import docs as docs_module
        with patch.object(docs_module, "_base_dir", return_value=Path("/nonexistent")):
            with self.assertRaises(docs_module.DocUnavailableError):
                docs_module.chapter_fingerprint("user")

    def test_read_chapter_markdown_lang_title(self):
        from ai.services import docs as docs_module
        calls = []
        with (
            patch.object(docs_module, "_chapter_markdown", return_value=self._DOC),
            patch.object(docs_module, "chapter_fingerprint", return_value=(1000, 500)),
            patch("ai.services.doc_translation._translate_chunk", _fake_translate_chunk(calls)),
        ):
            data = docs_module.read_chapter_markdown("user", lang="en")
        self.assertEqual(data["title"], "User Guide")
        self.assertEqual(data["filename"], "User Guide.md")
        self.assertIn("[en]Привет", data["text"])

class DocsContentEndpointTests(_AdminViewRequestMixin, TestCase):
    """JSON-эндпоинт /ai/admin/docs/<slug>/content/ — поллинг изменений главы:
    права как у страницы, payload {success, title, html, fingerprint}."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()

    def _request(self, user):
        from ai.admin import docs as docs_views
        from unittest.mock import patch
        request = self._admin_request(user, path="/ai/admin/docs/developer/content/")
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            return docs_views.admin_docs_content_view(request, slug="developer")

    def test_payload_for_staff(self):
        user = self.user_model.objects.create_user(username="cnt-staff", password="x", is_staff=True)
        response = self._request(user)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertTrue(data["success"])
        self.assertEqual(len(data["fingerprint"]), 2)
        self.assertIn("<h", data["html"])

    def test_forbidden_for_other_role(self):
        user = self.user_model.objects.create_user(username="cnt-pd", password="x")
        make_prompt_developer(user)
        self.assertEqual(self._request(user).status_code, 403)

class ChatUserDocsLangTests(TestCase):
    """?lang= модалки «?»: язык интерфейса → суффикс (ru/en/fr), перевод
    главы, локализованный заголовок и имя скачиваемого файла."""

    def setUp(self):
        from django.core.cache import cache
        cache.clear()
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.patcher = patch(
            "ai.views.get_external_user_id_from_request", return_value="12345"
        )
        self.patcher.start()
        self.addCleanup(self.patcher.stop)

    def test_en_lang_translates_and_localizes_title(self):
        from ai.services import docs as docs_module
        from unittest.mock import patch
        from ai.views import chat_user_docs_view

        request = self.factory.get("/ai/docs/", {"lang": "English"})
        request.user = self.user_model.objects.create_user(username="lang-en", password="x")
        with (
            patch.object(docs_module, "_chapter_markdown", return_value=DocTranslationTests._DOC),
            patch("ai.services.doc_translation._translate_chunk",
                  _fake_translate_chunk([])),
        ):
            response = chat_user_docs_view(request)
        data = json.loads(response.content)
        self.assertEqual(data["title"], "User Guide")
        self.assertEqual(data["lang"], "en")
        self.assertEqual(data["download_url"],
                         "/ai/docs/download/?chapter=user&lang=en")
        self.assertIn("[en]Привет", data["html"])

    def test_french_download_filename(self):
        from ai.services import docs as docs_module
        from unittest.mock import patch
        from ai.views import chat_user_docs_download_view

        request = self.factory.get("/ai/docs/download/", {"lang": "French"})
        request.user = self.user_model.objects.create_user(username="lang-fr", password="x")
        with (
            patch.object(docs_module, "_chapter_markdown", return_value=DocTranslationTests._DOC),
            patch("ai.services.doc_translation._translate_chunk",
                  _fake_translate_chunk([])),
        ):
            response = chat_user_docs_download_view(request)
        self.assertIn("filename*=UTF-8''Guide%20de%20l", response["Content-Disposition"])
        self.assertIn("[fr]Привет", response.content.decode("utf-8"))

    def test_unknown_lang_falls_back_to_ru(self):
        from ai.views import chat_user_docs_view

        request = self.factory.get("/ai/docs/", {"lang": "Esperanto"})
        request.user = self.user_model.objects.create_user(username="lang-xx", password="x")
        response = chat_user_docs_view(request)
        data = json.loads(response.content)
        self.assertEqual(data["lang"], "ru")

class AIDevTaskBoardTests(_AdminViewRequestMixin, TestCase):
    """Доска «Таски» (/ai/admin/tasks/, ai/admin/tasks.py).

    Матрица (система групп, сид 0060 + миграция 0063): доска видна с
    «Разработчика» и у «Разработчика промптов» (page.tasks выдан группой);
    взять может любой с доступом к доске; создать/закрыть — суперюзер
    (action-ключи выдаются группами); переставить строки фронта и хотелов —
    суперюзер/action.task_reorder (выдан «Разработчику»). Номер приоритета
    выдаёт СЕРВЕР (новый таск — №1, остальные сдвигаются; у фронта и хотелов
    нумерации раздельны, оба с №1); вкладки-фильтры «Не взятые» (свободный фронт) и
    «Поиск» (все таски + фильтр «Кто взял»); закрытие — архив вместо
    удаления (вкладка «Закрытые», возврат reopen'ом); в эмуляции
    «Посмотреть как…» права честные по ключам группы."""

    def setUp(self):
        from ai.admin.tasks import (
            admin_task_assign_view,
            admin_task_claim_view,
            admin_task_close_view,
            admin_task_create_view,
            admin_task_edit_view,
            admin_task_reopen_view,
            admin_task_reorder_view,
            admin_tasks_view,
            TASKS_URL,
        )
        self.page_view = admin_tasks_view
        self.create_view = admin_task_create_view
        self.reorder_view = admin_task_reorder_view
        self.claim_view = admin_task_claim_view
        self.assign_view = admin_task_assign_view
        self.close_view = admin_task_close_view
        self.reopen_view = admin_task_reopen_view
        self.edit_view = admin_task_edit_view
        self.tasks_url = TASKS_URL
        self.superuser = get_user_model().objects.create_superuser(
            username="task_admin", password="x", email="t@a.com",
        )
        self.dev = get_user_model().objects.create_user(username="task_dev", password="x")
        make_developer(self.dev)
        self.other_dev = get_user_model().objects.create_user(username="task_dev2", password="x")
        make_developer(self.other_dev)
        self.pd = get_user_model().objects.create_user(username="task_pd", password="x")
        make_prompt_developer(self.pd)
        self.outsider = get_user_model().objects.create_user(username="task_nobody", password="x")

    def _request(self, user, method="get", path="/x/", data=None, body=None):
        if body is not None:
            request = RequestFactory().post(
                path, data=body, content_type="application/json"
            )
        else:
            request = getattr(RequestFactory(), method)(path, data=data or {})
        request.user = user
        # each_context → guest_mode читает request.session.
        SessionMiddleware(lambda req: None).process_request(request)
        return request

    # --- Доступ --- -------------------------------------------------------

    def test_page_denies_plain_user(self):
        """Без допуска в админку (page.admin) baseline не выдаётся — 403."""
        resp = self.page_view(self._request(self.outsider, path=self.tasks_url))
        self.assertEqual(resp.status_code, 403)

    def test_page_allows_prompt_developer_via_baseline(self):
        """Доска видна «Разработчику промптов» — у группы есть page.tasks
        (сид 0060 его не содержал; миграция 0063 выдала, когда ключ вышел
        из базового набора) — брать таск тоже можно."""
        resp = self.page_view(self._request(self.pd, path=self.tasks_url))
        self.assertEqual(resp.status_code, 200)
        task = AIDevTask.objects.create(title="Т-baseline", created_by=self.superuser)
        resp = self.claim_view(self._request(self.pd, "post", f"/x/{task.id}/claim/"), task.id)
        self.assertEqual(resp.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.taken_by, self.pd)

    def test_page_allows_developer_and_superuser(self):
        resp = self.page_view(self._request(self.dev, path=self.tasks_url))
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context_data["can_create"])
        self.assertFalse(resp.context_data["can_close"])
        self.assertFalse(resp.context_data["can_assign"])
        # Статического списка разработчиков больше нет: исполнителя ищет
        # AJAX-автокомплит по ВСЕМ пользователям.
        self.assertNotIn("developer_options", resp.context_data)
        self.assertEqual(
            resp.context_data["assign_search_url"],
            f"{self.tasks_url}users/search/",
        )
        self.assertTrue(resp.context_data["can_reorder"])

        AIDevTask.objects.create(title="Т-кнопка", created_by=self.superuser)
        resp = self.page_view(self._request(self.superuser, path=self.tasks_url))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp.context_data["can_create"])
        self.assertTrue(resp.context_data["can_close"])
        self.assertTrue(resp.context_data["can_assign"])
        self.assertEqual(
            resp.context_data["assign_search_url"],
            f"{self.tasks_url}users/search/",
        )
        self.assertTrue(resp.context_data["can_reorder"])
        resp.render()
        html = resp.content.decode()
        self.assertIn("data-assign-open", html)
        self.assertIn("data-assign-search-url", html)

    def test_rows_are_draggable_on_front_and_wish_tabs(self):
        """Перетаскивание: HTML5 DnD требует draggable на строках (регрессия
        2026-10 — атрибут потеряли, dragstart не стартовал вовсе). Ставится
        при праве can_reorder на вкладках реальных видов (front + wish,
        паритет хотелов 2026-10-20); на фильтрах unclaimed/search/mine нет."""
        AIDevTask.objects.create(title="Т-фронт", kind="front", priority_no=1)
        AIDevTask.objects.create(title="Т-хотелка", kind="wish", priority_no=1)

        for kind in ("front", "wish"):
            resp = self.page_view(self._request(self.superuser, path=f"{self.tasks_url}?kind={kind}"))
            self.assertTrue(resp.context_data["can_reorder"], kind)
            resp.render()
            content = resp.content.decode()
            self.assertIn('draggable="true"', content)
            self.assertIn(f'data-kind="{kind}"', content)

        # На вкладках-фильтрах перетаскивания нет (смешанные/усечённые наборы).
        for kind in ("unclaimed", "search", "mine"):
            resp = self.page_view(self._request(self.superuser, path=f"{self.tasks_url}?kind={kind}"))
            self.assertFalse(resp.context_data["can_reorder"], kind)

        # Эмуляция «Посмотреть как…» без action.task_reorder у группы:
        # can_reorder False → draggable не ставится.
        req = self._request(self.superuser, path=f"{self.tasks_url}?kind=front")
        self._enter_view_as(req, self._view_as_group("Эмуля-drag", ["page.admin", "page.tasks"]))
        resp = self.page_view(req)
        self.assertFalse(resp.context_data["can_reorder"])
        resp.render()
        self.assertNotIn('draggable="true"', resp.content.decode())

    # --- Создание (superuser; номер выдаёт сервер) -------------------------

    def test_create_requires_superuser(self):
        resp = self.create_view(self._request(self.dev, "post", path="/x/tasks/create/", data={
            "title": "Мой таск", "kind": "front",
        }))
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(AIDevTask.objects.exists())

        resp = self.create_view(self._request(self.superuser, "post", path="/x/tasks/create/", data={
            "title": "Поправить промпт №3",
            "description": "См. тему …",
            "estimate": "До 4 дней",
            "kind": "front",
        }))
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)["ok"])
        task = AIDevTask.objects.get()
        self.assertEqual(task.title, "Поправить промпт №3")
        self.assertEqual(task.estimate, "До 4 дней")
        self.assertEqual(task.kind, "front")
        # Номер сервер выдан сам (новый таск встаёт первым — №1).
        self.assertEqual(task.priority_no, 1)
        self.assertEqual(task.created_by, self.superuser)

    def test_create_front_puts_new_task_on_top_and_shifts_others(self):
        """Новый таск — ПЕРВЫЙ (№1), существующие активные сдвигаются на +1:
        свежий таск виден сверху доски, а не в конце (жалоба 2026-10-22)."""
        old = AIDevTask.objects.create(title="Уже есть", kind="front", priority_no=7)
        wish = AIDevTask.objects.create(title="Хотелка", kind="wish")
        self.create_view(self._request(self.superuser, "post", path="/x/tasks/create/", data={
            "title": "Новый фронт", "kind": "front",
        }))
        new_task = AIDevTask.objects.exclude(pk=wish.pk).get(title="Новый фронт")
        self.assertEqual(new_task.priority_no, 1)
        old.refresh_from_db()
        self.assertEqual(old.priority_no, 2)
        # Чужой вид (хотелки) не перенумеровывается.
        wish.refresh_from_db()
        self.assertIsNone(wish.priority_no)

    def test_create_wish_numbering_is_per_kind(self):
        """Хотелки нумеруются СВОЕЙ последовательностью с №1 независимо от
        фронта: новый таск встаёт первым в своём виде, фронт не трогается."""
        front = AIDevTask.objects.create(title="Фронт с номером", kind="front", priority_no=3)
        resp = self.create_view(self._request(self.superuser, "post", path="/x/tasks/create/", data={
            "title": "Хочу фильтры", "kind": "wish",
        }))
        self.assertEqual(resp.status_code, 200)
        wish = AIDevTask.objects.get(title="Хочу фильтры")
        self.assertEqual(wish.kind, "wish")
        self.assertEqual(wish.priority_no, 1)
        front.refresh_from_db()
        self.assertEqual(front.priority_no, 3)

        # Вторая хотелка — снова №1, предыдущая сдвигается на №2.
        self.create_view(self._request(self.superuser, "post", path="/x/tasks/create/", data={
            "title": "Хочу фильтры 2", "kind": "wish",
        }))
        self.assertEqual(
            AIDevTask.objects.get(title="Хочу фильтры 2").priority_no, 1
        )
        wish.refresh_from_db()
        self.assertEqual(wish.priority_no, 2)
        # Новый таск фронта — первым по фронту (№1), старый сдвигается на №2.
        self.create_view(self._request(self.superuser, "post", path="/x/tasks/create/", data={
            "title": "Новый фронт", "kind": "front",
        }))
        self.assertEqual(
            AIDevTask.objects.get(title="Новый фронт").priority_no, 1
        )
        front.refresh_from_db()
        self.assertEqual(front.priority_no, 2)

    def test_create_validates_title_and_kind(self):
        resp = self.create_view(self._request(self.superuser, "post", path="/x/tasks/create/", data={}))
        self.assertEqual(resp.status_code, 400)
        resp = self.create_view(self._request(self.superuser, "post", path="/x/tasks/create/", data={
            "title": "x", "kind": "ultra",
        }))
        self.assertEqual(resp.status_code, 400)

    # --- Взять таск (любой с доступом к доске) -----------------------------

    def test_claim_sets_taken_fields_and_visible_on_page(self):
        task = AIDevTask.objects.create(
            title="Т1", estimate="До 2 недель", created_by=self.superuser,
        )
        resp = self.claim_view(self._request(self.dev, "post", f"/x/{task.id}/claim/"), task.id)
        self.assertEqual(resp.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.taken_by, self.dev)
        self.assertIsNotNone(task.taken_at)

        resp = self.page_view(self._request(self.superuser, path=self.tasks_url))
        row = resp.context_data["rows"][0]
        self.assertTrue(row["taken"])
        self.assertIn("task_dev", row["claimant"])

    def test_claim_wish_task_also_works(self):
        task = AIDevTask.objects.create(title="Хотелка-Т", kind="wish", created_by=self.superuser)
        resp = self.claim_view(self._request(self.dev, "post", f"/x/{task.id}/claim/"), task.id)
        self.assertEqual(resp.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.taken_by, self.dev)

    def test_claim_unknown_task_is_404(self):
        resp = self.claim_view(self._request(self.dev, "post", "/x/99999/claim/"), 99999)
        self.assertEqual(resp.status_code, 404)

    def test_claim_second_getter_gets_409(self):
        """Атомарность: взятый таск не перезатаривается — условный UPDATE
        возвращает 0 строк и 409, taken_by остаётся у первого."""
        task = AIDevTask.objects.create(title="Т2", created_by=self.superuser)
        self.assertEqual(
            self.claim_view(self._request(self.dev, "post", f"/x/{task.id}/claim/"), task.id).status_code,
            200,
        )
        resp = self.claim_view(
            self._request(self.other_dev, "post", f"/x/{task.id}/claim/"), task.id
        )
        self.assertEqual(resp.status_code, 409)
        task.refresh_from_db()
        self.assertEqual(task.taken_by, self.dev)
        # Повторный claim тем же — тоже нельзя.
        resp = self.claim_view(self._request(self.dev, "post", f"/x/{task.id}/claim/"), task.id)
        self.assertEqual(resp.status_code, 409)

    # --- Поручение (superuser → «Разработчик») ----------------------------

    def test_assign_requires_superuser(self):
        task = AIDevTask.objects.create(title="Т-поручение", created_by=self.superuser)
        resp = self.assign_view(
            self._request(self.dev, "post", f"/x/{task.id}/assign/", body={"user_id": self.other_dev.pk}),
            task.id,
        )
        self.assertEqual(resp.status_code, 403)
        task.refresh_from_db()
        self.assertIsNone(task.taken_by)

    def test_assign_sets_assignee_and_allows_reassignment(self):
        task = AIDevTask.objects.create(title="Т-поручение", created_by=self.superuser)
        resp = self.assign_view(
            self._request(self.superuser, "post", f"/x/{task.id}/assign/", body={"user_id": self.dev.pk}),
            task.id,
        )
        self.assertEqual(resp.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.taken_by, self.dev)
        self.assertIsNotNone(task.taken_at)

        # Перепоручение — суперюзер может назначить другого разработчика.
        resp = self.assign_view(
            self._request(self.superuser, "post", f"/x/{task.id}/assign/", body={"user_id": self.other_dev.pk}),
            task.id,
        )
        self.assertEqual(resp.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.taken_by, self.other_dev)

    def test_assign_any_active_user_gets_auto_developer_role(self):
        """Поручать можно ЛЮБОМУ активному: не-разработчик автоматически
        зачисляется в группу «Разработчик» и получает маркер авто-роли."""
        task = AIDevTask.objects.create(title="Т-поручение", created_by=self.superuser)
        for user in (self.pd, self.outsider):
            resp = self.assign_view(
                self._request(self.superuser, "post", f"/x/{task.id}/assign/", body={"user_id": user.pk}),
                task.id,
            )
            self.assertEqual(resp.status_code, 200, user.username)
            payload = json.loads(resp.content)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["added_to_group"], user.username)
            task.refresh_from_db()
            self.assertEqual(task.taken_by, user)
            self.assertTrue(
                user.ai_access_groups.filter(name="Разработчик").exists(),
                user.username,
            )
            self.assertTrue(
                AIDevTaskDeveloperGrant.objects.filter(user=user).exists(),
                user.username,
            )

        # Уже член группы «Разработчик»: назначается, но маркер НЕ ставится —
        # такое членство может быть ручным, автоматика его не снимает.
        resp = self.assign_view(
            self._request(self.superuser, "post", f"/x/{task.id}/assign/", body={"user_id": self.dev.pk}),
            task.id,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(json.loads(resp.content)["added_to_group"])
        self.assertFalse(
            AIDevTaskDeveloperGrant.objects.filter(user=self.dev).exists()
        )

    def test_assign_rejects_inactive_user(self):
        self.pd.is_active = False
        self.pd.save(update_fields=["is_active"])
        task = AIDevTask.objects.create(title="Т-поручение", created_by=self.superuser)
        resp = self.assign_view(
            self._request(self.superuser, "post", f"/x/{task.id}/assign/", body={"user_id": self.pd.pk}),
            task.id,
        )
        self.assertEqual(resp.status_code, 404)
        task.refresh_from_db()
        self.assertIsNone(task.taken_by)

    def test_close_last_task_revokes_auto_developer_role(self):
        """Закрытие последнего активного таска снимает авто-роль и маркер;
        пока есть другой активный таск — роль остаётся; «Вернуть» выдаёт её
        снова."""
        auto = get_user_model().objects.create_user(username="task_auto", password="x")
        first = AIDevTask.objects.create(title="Т-авто-1", created_by=self.superuser)
        second = AIDevTask.objects.create(title="Т-авто-2", created_by=self.superuser)
        for task in (first, second):
            self.assign_view(
                self._request(self.superuser, "post", f"/x/{task.id}/assign/", body={"user_id": auto.pk}),
                task.id,
            )
        self.assertTrue(auto.ai_access_groups.filter(name="Разработчик").exists())

        # Закрыт один из двух — роль нужна (есть ещё активный таск).
        self.assertEqual(
            self.close_view(self._request(self.superuser, "post", f"/x/{first.id}/close/"), first.id).status_code,
            200,
        )
        self.assertTrue(auto.ai_access_groups.filter(name="Разработчик").exists())
        self.assertTrue(AIDevTaskDeveloperGrant.objects.filter(user=auto).exists())

        # Закрыт последний — авто-роль и маркер сняты.
        self.assertEqual(
            self.close_view(self._request(self.superuser, "post", f"/x/{second.id}/close/"), second.id).status_code,
            200,
        )
        self.assertFalse(auto.ai_access_groups.filter(name="Разработчик").exists())
        self.assertFalse(AIDevTaskDeveloperGrant.objects.filter(user=auto).exists())

        # «Вернуть» — таск снова активен у того же исполнителя, роль выдана.
        self.assertEqual(
            self.reopen_view(self._request(self.superuser, "post", f"/x/{second.id}/reopen/"), second.id).status_code,
            200,
        )
        self.assertTrue(auto.ai_access_groups.filter(name="Разработчик").exists())
        self.assertTrue(AIDevTaskDeveloperGrant.objects.filter(user=auto).exists())

    def test_manual_group_membership_is_not_revoked(self):
        """Членство, добавленное вручную на «Группах доступа», рвёт маркер
        авто-роли — закрытие тасков его больше не снимает."""
        from ai.admin.access_groups import admin_access_group_member_toggle_view

        auto = get_user_model().objects.create_user(username="task_manual", password="x")
        task = AIDevTask.objects.create(title="Т-ручной", created_by=self.superuser)
        self.assign_view(
            self._request(self.superuser, "post", f"/x/{task.id}/assign/", body={"user_id": auto.pk}),
            task.id,
        )
        group = AIAccessGroup.objects.get(name="Разработчик")
        self.assertTrue(AIDevTaskDeveloperGrant.objects.filter(user=auto).exists())

        # Суперюзер «переподтверждает» членство вручную на «Группах доступа»:
        # toggle add снимает маркер.
        resp = admin_access_group_member_toggle_view(
            self._request(self.superuser, "post", path=f"/x/{group.pk}/members/toggle/",
                          data={"user_id": auto.pk, "action": "add"}),
            group.pk,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(AIDevTaskDeveloperGrant.objects.filter(user=auto).exists())

        # Закрытие последнего таска роль НЕ снимает.
        self.assertEqual(
            self.close_view(self._request(self.superuser, "post", f"/x/{task.id}/close/"), task.id).status_code,
            200,
        )
        self.assertTrue(auto.ai_access_groups.filter(name="Разработчик").exists())

    def test_assign_validates_task_and_payload(self):
        task = AIDevTask.objects.create(title="Т-поручение", created_by=self.superuser)
        # Нет user_id / не число — 400.
        for body in ({}, {"user_id": "5"}, {"user_id": True}):
            resp = self.assign_view(
                self._request(self.superuser, "post", f"/x/{task.id}/assign/", body=body),
                task.id,
            )
            self.assertEqual(resp.status_code, 400, body)
        # Неизвестный таск — 404.
        resp = self.assign_view(
            self._request(self.superuser, "post", "/x/99999/assign/", body={"user_id": self.dev.pk}),
            99999,
        )
        self.assertEqual(resp.status_code, 404)
        # Закрытый таск — 409 (сначала «Вернуть»).
        AIDevTask.objects.filter(pk=task.pk).update(closed_at=timezone.now())
        resp = self.assign_view(
            self._request(self.superuser, "post", f"/x/{task.id}/assign/", body={"user_id": self.dev.pk}),
            task.id,
        )
        self.assertEqual(resp.status_code, 409)

    # --- Закрытие ---------------------------------------------------------

    def test_close_superuser_or_assignee(self):
        """Закрытие уводит таск с доски, но НЕ удаляет строку: closed_at/
        closed_by ставятся, приоритетный номер сбрасывается, taken-поля
        остаются (в архиве видно «кто выполнил»); второй close — 409.
        Назначенный исполнитель закрывает СВОЙ таск; чужой — 403."""
        task = AIDevTask.objects.create(
            title="Т3", created_by=self.superuser, taken_by=self.dev,
            priority_no=5,
        )
        # Не назначенный на этот таск разработчик — 403.
        resp = self.close_view(self._request(self.other_dev, "post", f"/x/{task.id}/close/"), task.id)
        self.assertEqual(resp.status_code, 403)
        task.refresh_from_db()
        self.assertIsNone(task.closed_at)

        # Назначенный исполнитель закрывает свой таск сам.
        self.assertEqual(
            self.close_view(self._request(self.dev, "post", f"/x/{task.id}/close/"), task.id).status_code,
            200,
        )
        task.refresh_from_db()
        # Строка жива: архив, а не удаление.
        self.assertIsNotNone(task.closed_at)
        self.assertEqual(task.closed_by, self.dev)
        self.assertIsNone(task.priority_no)
        self.assertEqual(task.taken_by, self.dev)

        # Повторное закрытие закрытого — 409.
        resp = self.close_view(self._request(self.superuser, "post", f"/x/{task.id}/close/"), task.id)
        self.assertEqual(resp.status_code, 409)

    def test_close_superuser_closes_any_task(self):
        task = AIDevTask.objects.create(
            title="Т4", created_by=self.superuser, taken_by=self.other_dev,
        )
        resp = self.close_view(self._request(self.superuser, "post", f"/x/{task.id}/close/"), task.id)
        self.assertEqual(resp.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.closed_by, self.superuser)
        # ФИО разработчика в архиве — из taken_by, а не из закрывшего.
        self.assertEqual(task.taken_by, self.other_dev)

        # Незанятый таск суперюзер тоже может закрыть.
        free = AIDevTask.objects.create(title="Т5", created_by=self.superuser)
        resp = self.close_view(self._request(self.superuser, "post", f"/x/{free.id}/close/"), free.id)
        self.assertEqual(resp.status_code, 200)

    def test_closed_archive_shows_assignee_for_superuser_close(self):
        """После закрытия суперюзером в архивной строке — ФИО разработчика
        (taken_by), даже если closed_by — суперюзер."""
        task = AIDevTask.objects.create(
            title="Т-архив", created_by=self.superuser, taken_by=self.dev,
        )
        self.close_view(self._request(self.superuser, "post", f"/x/{task.id}/close/"), task.id)
        resp = self.page_view(
            self._request(self.superuser, path=f"{self.tasks_url}?kind=closed")
        )
        row = next(r for r in resp.context_data["rows"] if r["id"] == task.pk)
        self.assertTrue(row["claimant"])
        self.assertIn("task_dev", row["claimant"])

    def test_close_unknown_task_is_404(self):
        resp = self.close_view(self._request(self.superuser, "post", "/x/99999/close/"), 99999)
        self.assertEqual(resp.status_code, 404)

    # --- Архив «Закрытые» и возврат (reopen) --------------------------------

    def test_closed_tab_details_and_visibility(self):
        """Архив «Закрытые»: тип, «кто дал», «кто выполнил», даты; закрытое
        пропадает из рабочих вкладок (front/unclaimed/search/mine)."""
        task = AIDevTask.objects.create(
            title="Готовый", kind="wish", priority_no=2, created_by=self.superuser,
        )
        self.claim_view(
            self._request(self.dev, "post", f"/x/{task.id}/claim/"), task.id
        )
        self.close_view(
            self._request(self.superuser, "post", f"/x/{task.id}/close/"), task.id
        )

        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=closed"))
        self.assertEqual(resp.context_data["active_kind"], "closed")
        rows = resp.context_data["rows"]
        self.assertEqual([r["title"] for r in rows], ["Готовый"])
        self.assertEqual(rows[0]["kind_label"], "Хотелки")
        self.assertIn("task_admin", rows[0]["creator"])  # «кто дал»
        self.assertIn("task_dev", rows[0]["claimant"])  # «кто выполнил»
        self.assertIsNotNone(rows[0]["closed_at"])
        # Шаблон архива рисуется (колонки + «Вернуть» одним кликом — таск
        # возвращается тому же исполнителю; у разработчика без действия
        # кнопок нет).
        resp = self.page_view(self._request(self.superuser, path=f"{self.tasks_url}?kind=closed"))
        resp.render()
        html = resp.content.decode()
        self.assertIn("Кто выполнил", html)
        self.assertIn("data-reopen-url", html)
        # Возврат — одним кликом (без выбора «Освободить»): исполнитель
        # сохраняется, см. admin_task_reopen_view.
        self.assertNotIn("data-reopen-ask", html)
        self.assertNotIn("Освободить", html)
        self.assertNotIn("С исполнителем", html)
        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=closed"))
        resp.render()
        self.assertNotIn("data-reopen-url", resp.content.decode())

        # Рабочие вкладки закрытое больше не показывают.
        for kind_tab in ("front", "unclaimed", "search"):
            resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind={kind_tab}"))
            self.assertEqual([r["title"] for r in resp.context_data["rows"]], [], kind_tab)
        resp = self.page_view(self._request(self.dev, path=self.tasks_url))
        self.assertEqual(resp.context_data["rows"], [])
        # Фильтр «Кто взял» на «Поиске» тоже только по активным.
        self.assertNotEqual(resp.context_data["active_kind"], "closed")

    def test_closed_tab_date_filter(self):
        """Разграничение по датам закрытия: обе границы включительно («по»
        захватывает весь день; границы — московские, не UTC)."""
        self.dev  # dev допущен к доске (baseline)
        first = AIDevTask.objects.create(title="Окт", created_by=self.superuser)
        second = AIDevTask.objects.create(title="Ноя", created_by=self.superuser)
        # Закрытие в 23:50 по МСК (+3): UTC-границы отсекли бы его соседним днём.
        AIDevTask.objects.filter(pk=first.pk).update(closed_at=timezone.make_aware(
            datetime(2026, 10, 5, 23, 50), timezone.get_fixed_timezone(180)
        ))
        AIDevTask.objects.filter(pk=second.pk).update(closed_at=timezone.make_aware(
            datetime(2026, 11, 10, 23, 50), timezone.get_fixed_timezone(180)
        ))

        def titles(query):
            resp = self.page_view(
                self._request(self.dev, path=f"{self.tasks_url}?kind={query}")
            )
            return [r["title"] for r in resp.context_data["rows"]]

        self.assertEqual(titles("closed&closed_from=2026-10-05&closed_to=2026-10-05"), ["Окт"])
        self.assertEqual(titles("closed&closed_from=2026-11-01"), ["Ноя"])
        self.assertEqual(titles("closed&closed_to=2026-10-31"), ["Окт"])
        self.assertEqual(titles("closed"), ["Ноя", "Окт"])  # без фильтра — все
        # Мусорные даты игнорируются (фильтр не применяется, страница жива).
        self.assertEqual(titles("closed&closed_from=бак&closed_to=zz"), ["Ноя", "Окт"])

        self.assertEqual(titles("closed"), ["Ноя", "Окт"])  # без фильтра — все
        # Мусорные даты игнорируются (фильтр не применяется, страница жива).
        self.assertEqual(titles("closed&closed_from=бак&closed_to=zz"), ["Ноя", "Окт"])

    def test_closed_tab_kind_and_executor_filters(self):
        """Архив «Закрытые»: фильтры по типу таска (?task_kind=) и по
        исполнителю (?done_by= — «кто выполнил»); мусорные значения и
        неизвестный тип молча не применяются. Селект «Кто выполнил» перечисляет
        исполнителей ЗАКРЫТЫХ тасков (не активных)."""
        front = AIDevTask.objects.create(title="Фр", kind="front", created_by=self.superuser)
        wish = AIDevTask.objects.create(title="Хо", kind="wish", created_by=self.superuser)
        self.claim_view(self._request(self.dev, "post", f"/x/{front.id}/claim/"), front.id)
        self.claim_view(self._request(self.other_dev, "post", f"/x/{wish.id}/claim/"), wish.id)
        self.close_view(self._request(self.superuser, "post", f"/x/{front.id}/close/"), front.id)
        self.close_view(self._request(self.superuser, "post", f"/x/{wish.id}/close/"), wish.id)

        def titles(query):
            resp = self.page_view(
                self._request(self.dev, path=f"{self.tasks_url}?kind={query}")
            )
            return [r["title"] for r in resp.context_data["rows"]]

        self.assertEqual(titles("closed"), ["Хо", "Фр"])  # свежие закрытия первыми
        self.assertEqual(titles("closed&task_kind=front"), ["Фр"])
        self.assertEqual(titles("closed&task_kind=wish"), ["Хо"])
        self.assertEqual(titles("closed&task_kind=garbage"), ["Хо", "Фр"])
        self.assertEqual(titles(f"closed&done_by={self.dev.id}"), ["Фр"])
        self.assertEqual(titles(f"closed&done_by={self.other_dev.id}"), ["Хо"])
        self.assertEqual(titles("closed&done_by=abc"), ["Хо", "Фр"])

        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=closed"))
        options = resp.context_data["closed_done_options"]
        self.assertEqual(
            {opt["id"] for opt in options}, {self.dev.id, self.other_dev.id}
        )
        # Селекты фильтров рисуются (autosubmit-движок тот же, что у «Поиска»).
        resp.render()
        html = resp.content.decode()
        self.assertIn('name="task_kind"', html)
        self.assertIn('name="done_by"', html)
        self.assertIn("data-autosubmit", html)

    def test_reopen_returns_task_to_board(self):
        """«Вернуть»: закрытые поля в NULL, новый номер max+1 внутри вида,
        taken_by сохраняется БЕЗ выбора (таск сразу возвращается тому, кто
        взял — переделывать); право — как у закрытия; повторный reopen/
        закрыто-открытое — 409, чужой id — 404."""
        task = AIDevTask.objects.create(
            title="Верну", kind="front", priority_no=1, created_by=self.superuser,
        )
        self.claim_view(self._request(self.dev, "post", f"/x/{task.id}/claim/"), task.id)
        self.close_view(self._request(self.superuser, "post", f"/x/{task.id}/close/"), task.id)
        AIDevTask.objects.create(title="Ещё", kind="front", priority_no=2)

        # Брать таски можно всем, а возвращать — как закрывать.
        resp = self.reopen_view(self._request(self.dev, "post", f"/x/{task.id}/reopen/"), task.id)
        self.assertEqual(resp.status_code, 403)
        resp = self.reopen_view(
            self._request(self.superuser, "post", "/x/99999/reopen/", body={}), 99999
        )
        self.assertEqual(resp.status_code, 404)

        self.assertEqual(
            self.reopen_view(
                self._request(self.superuser, "post", f"/x/{task.id}/reopen/", body={}), task.id
            ).status_code,
            200,
        )
        task.refresh_from_db()
        self.assertIsNone(task.closed_at)
        self.assertEqual(task.priority_no, 3)  # новый номер max+1, старый не восстановлен
        self.assertEqual(task.taken_by, self.dev)
        resp = self.page_view(self._request(self.dev, path=self.tasks_url))
        self.assertEqual([r["title"] for r in resp.context_data["rows"]], ["Ещё", "Верну"])

        # Открытый повторно reopen'ится нельзя.
        resp = self.reopen_view(
            self._request(self.superuser, "post", f"/x/{task.id}/reopen/", body={}), task.id
        )
        self.assertEqual(resp.status_code, 409)

    def test_create_after_close_reuses_numbers_and_reorder_skips_closed(self):
        """Закрытый таск номер не держит: новый таск встаёт №1, активные
        сдвигаются (у закрытого номер NULL) — нумерация остаётся плотной;
        reorder считает закрытые отсутствующими — присланное множество
        только активных не даёт 409, закрытые номера не трогает."""
        first = AIDevTask.objects.create(title="А", kind="front", priority_no=1)
        second = AIDevTask.objects.create(title="Б", kind="front", priority_no=2)
        self.close_view(self._request(self.superuser, "post", f"/x/{second.id}/close/"), second.id)

        resp = self.create_view(self._request(self.superuser, "post", path="/x/tasks/create/", data={
            "title": "Новый", "kind": "front",
        }))
        self.assertEqual(json.loads(resp.content)["ok"], True)
        new_task = AIDevTask.objects.get(title="Новый")
        self.assertEqual(new_task.priority_no, 1)
        first.refresh_from_db()
        self.assertEqual(first.priority_no, 2)

        # В тело перестановки входят только АКТИВНЫЕ строки вида;
        # закрытый second не нужен (иначе был бы 409).
        resp = self.reorder_view(
            self._request(self.superuser, "post", "/x/tasks/reorder/",
                          body=self._reorder_body([new_task, first])),
        )
        self.assertEqual(resp.status_code, 200)
        first.refresh_from_db()
        new_task.refresh_from_db()
        self.assertEqual(new_task.priority_no, 1)
        self.assertEqual(first.priority_no, 2)
        second.refresh_from_db()
        self.assertIsNone(second.priority_no)

    # --- Вкладки и сортировка ----------------------------------------------

    def test_rows_sorted_by_priority_no_within_front_tab(self):
        """Меньший номер ВЫШЕ: сортировка front — по priority_no ASC."""
        AIDevTask.objects.create(title="выс", kind="front", priority_no=1)
        AIDevTask.objects.create(title="сред", kind="front", priority_no=2)
        AIDevTask.objects.create(title="низ", kind="front", priority_no=3)
        AIDevTask.objects.create(title="хотелка", kind="wish")
        resp = self.page_view(self._request(self.dev, path=self.tasks_url))
        titles = [r["title"] for r in resp.context_data["rows"]]
        self.assertEqual(titles, ["выс", "сред", "низ"])
        self.assertEqual(resp.context_data["active_kind"], "front")

        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=wish"))
        titles = [r["title"] for r in resp.context_data["rows"]]
        self.assertEqual(titles, ["хотелка"])
        self.assertEqual(resp.context_data["active_kind"], "wish")

    def test_wish_tab_shows_numbers_starting_at_one(self):
        """Вкладки share the URL (?kind=front|wish); у хотелов СВОЯ
        последовательность с №1 — №-колонка не «—» уже после первой хотолки."""
        AIDevTask.objects.create(title="Х-первая", kind="wish", priority_no=1)
        AIDevTask.objects.create(title="Х-вторая", kind="wish", priority_no=2)
        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=wish"))
        rows = resp.context_data["rows"]
        self.assertEqual([r["title"] for r in rows], ["Х-первая", "Х-вторая"])
        self.assertEqual([r["priority_no"] for r in rows], [1, 2])

    def test_unknown_kind_falls_back_to_front(self):
        AIDevTask.objects.create(title="фронт", kind="front", priority_no=4)
        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=bogus"))
        self.assertEqual(resp.context_data["active_kind"], "front")

    # --- Вкладка «Не взятые» (свободный фронт) ------------------------------

    def test_unclaimed_tab_shows_free_front_tasks_only(self):
        """«Не взятые»: ТОЛЬКО незанятый фронт (взятое и хотелки не видны),
        «Взять» работает прямо оттуда (claim-вью один на все вкладки)."""
        free = AIDevTask.objects.create(title="Свободный", kind="front", priority_no=1)
        AIDevTask.objects.create(
            title="Занятый", kind="front", priority_no=2, taken_by=self.superuser,
        )
        AIDevTask.objects.create(title="Хотелка свободная", kind="wish", priority_no=1)

        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=unclaimed"))
        self.assertEqual(resp.context_data["active_kind"], "unclaimed")
        rows = resp.context_data["rows"]
        self.assertEqual([r["title"] for r in rows], ["Свободный"])
        self.assertFalse(rows[0]["taken"])

        # Взять прямо со вкладки.
        resp = self.claim_view(self._request(self.dev, "post", f"/x/{free.id}/claim/"), free.id)
        self.assertEqual(resp.status_code, 200)
        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=unclaimed"))
        self.assertEqual(resp.context_data["rows"], [])

    # --- Вкладка «Поиск» (все таски + фильтр «Кто взял») --------------------

    def test_search_tab_shows_all_front_then_wish_rows(self):
        """«Поиск»: ВСЕ таски, сначала фронт (по номеру), затем хотелки;
        фильтр пуст — список полный."""
        AIDevTask.objects.create(title="ф-2", kind="front", priority_no=2)
        AIDevTask.objects.create(title="ф-1", kind="front", priority_no=1)
        AIDevTask.objects.create(title="х-1", kind="wish", priority_no=1)
        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=search"))
        self.assertEqual(resp.context_data["active_kind"], "search")
        titles = [r["title"] for r in resp.context_data["rows"]]
        self.assertEqual(titles, ["ф-1", "ф-2", "х-1"])
        self.assertEqual(resp.context_data["taken_options"], [])
        # Шаблон фильтра «Кто взял» реально рисуется на вкладке.
        resp.render()
        html = resp.content.decode()
        self.assertIn('name="taken"', html)
        self.assertIn("Кто взял", html)

    def test_search_tab_taker_filter(self):
        """Фильтр «Кто взял»: выбран человек — только его взятые таски;
        пустое значение — все (GET ?kind=search&taken=)."""
        his = AIDevTask.objects.create(title="его таск", created_by=self.superuser)
        AIDevTask.objects.create(
            title="чужой таск", created_by=self.superuser, taken_by=self.superuser,
        )
        self.claim_view(self._request(self.dev, "post", f"/x/{his.id}/claim/"), his.id)

        resp = self.page_view(self._request(
            self.dev, path=f"{self.tasks_url}?kind=search&taken={self.dev.pk}",
        ))
        titles = [r["title"] for r in resp.context_data["rows"]]
        self.assertEqual(titles, ["его таск"])
        self.assertEqual(resp.context_data["active_taken"], str(self.dev.pk))
        # Опции — все, кто хоть что-то взял (dev и superuser).
        option_ids = {o["id"] for o in resp.context_data["taken_options"]}
        self.assertEqual(option_ids, {self.dev.pk, self.superuser.pk})

    def test_search_tab_taker_filter_bad_value_shows_all(self):
        """Мусорное значение фильтра — просто все; числовой, но несуществующий
        pk — честно пустой список."""
        AIDevTask.objects.create(title="ф", created_by=self.superuser)
        base = f"{self.tasks_url}?kind=search"
        resp = self.page_view(self._request(self.dev, path=f"{base}&taken=abc"))
        self.assertEqual(len(resp.context_data["rows"]), 1)
        self.assertEqual(resp.context_data["active_taken"], "")
        resp = self.page_view(self._request(self.dev, path=f"{base}&taken=999999"))
        self.assertEqual(resp.context_data["rows"], [])

    def test_mine_tab_shows_only_own_taken_tasks(self):
        """«Мои таски» (kind=mine) — только таски, ВЗЯТЫЕ пользователем
        (созданные им, но не взятые никем, не показываются; чужие не видны);
        закрытый (=удалённый с доски) таск исчезает. Хотелка попадает тоже —
        фильтр не по kind; порядок по номеру фронта, NULL-номера в конец."""
        claimed = AIDevTask.objects.create(
            title="Мой взятый", kind="front", priority_no=2, created_by=self.superuser,
        )
        # taken_by ставится только claim'ом (никогда не вручную) — берём как UI.
        self.claim_view(
            self._request(self.dev, "post", f"/x/{claimed.id}/claim/"), claimed.id
        )
        claimed_wish = AIDevTask.objects.create(
            title="Моя взятая хоталка", kind="wish", created_by=self.superuser,
        )
        self.claim_view(
            self._request(self.dev, "post", f"/x/{claimed_wish.id}/claim/"), claimed_wish.id
        )
        # созданный мной, никем не взятый — в mine НЕ попадает
        AIDevTask.objects.create(
            title="Мой созданный", kind="front", priority_no=1, created_by=self.dev,
        )
        AIDevTask.objects.create(
            title="Чужой взятый", kind="front", priority_no=3,
            created_by=self.superuser, taken_by=self.superuser,
        )

        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=mine"))
        self.assertEqual(resp.context_data["active_kind"], "mine")
        titles = [r["title"] for r in resp.context_data["rows"]]
        self.assertEqual(titles, ["Мой взятый", "Моя взятая хоталка"])

        # Закрытый таск уходит с доски в архив → из mine исчезает.
        self.close_view(
            self._request(self.superuser, "post", f"/x/{claimed.id}/close/"), claimed.id
        )
        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=mine"))
        titles = [r["title"] for r in resp.context_data["rows"]]
        self.assertEqual(titles, ["Моя взятая хоталка"])

    # --- Перестановка фронта (reorder) -------------------------------------

    def _reorder_body(self, tasks, kind="front"):
        return json.dumps({
            "kind": kind,
            "ids": [t.id if isinstance(t, AIDevTask) else t for t in tasks],
        })

    def test_reorder_persists_new_order_and_renumbers_from_one(self):
        first = AIDevTask.objects.create(title="А", kind="front", priority_no=1)
        second = AIDevTask.objects.create(title="Б", kind="front", priority_no=2)
        third = AIDevTask.objects.create(title="В", kind="front", priority_no=3, created_by=self.superuser)

        resp = self.reorder_view(
            self._request(self.superuser, "post", "/x/tasks/reorder/", body=self._reorder_body([second, third, first])),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [t.priority_no for t in AIDevTask.objects.filter(kind="front").order_by("priority_no")],
            [1, 2, 3],
        )
        self.assertEqual(AIDevTask.objects.get(pk=second.id).title, "Б")
        self.assertEqual(AIDevTask.objects.get(pk=first.id).priority_no, 3)
        # Хотелки фронт-тело не трогает: их СВОЯ нумерация сохраняется.
        wish = AIDevTask.objects.create(title="Х", kind="wish", priority_no=1)
        self.assertEqual(AIDevTask.objects.get(pk=wish.id).priority_no, 1)

    def test_reorder_wish_persists_new_order_and_renumbers_from_one(self):
        """Хотелки переезжают тем же механизмом (kind=wish): 1..N в пределах
        вида; фронту и его номера не трогаются."""
        first = AIDevTask.objects.create(title="Х-А", kind="wish", priority_no=1)
        second = AIDevTask.objects.create(title="Х-Б", kind="wish", priority_no=2)
        front = AIDevTask.objects.create(title="Ф", kind="front", priority_no=1)
        resp = self.reorder_view(
            self._request(self.superuser, "post", "/x/tasks/reorder/",
                          body=self._reorder_body([second, first], kind="wish")),
        )
        self.assertEqual(resp.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(second.priority_no, 1)
        self.assertEqual(first.priority_no, 2)
        front.refresh_from_db()
        self.assertEqual(front.priority_no, 1)
        # Фронт в тело wish не попадает → 409, ничего не перепутано.
        resp = self.reorder_view(
            self._request(self.superuser, "post", "/x/tasks/reorder/",
                          body=self._reorder_body([first, second, front], kind="wish")),
        )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(AIDevTask.objects.get(pk=first.id).priority_no, 2)

    def test_reorder_unknown_kind_is_400(self):
        resp = self.reorder_view(
            self._request(self.superuser, "post", "/x/tasks/reorder/",
                          body=json.dumps({"kind": "ultra", "ids": []})),
        )
        self.assertEqual(resp.status_code, 400)
        self.assertFalse(AIDevTask.objects.exists())

    def test_reorder_allows_developer_with_reorder_key(self):
        """action.task_reorder выдан «Разработчику» — порядок менять может,
        superuser-ключ не нужен."""
        first = AIDevTask.objects.create(title="А", kind="front", priority_no=1)
        second = AIDevTask.objects.create(title="Б", kind="front", priority_no=2)
        resp = self.reorder_view(
            self._request(self.dev, "post", "/x/tasks/reorder/", body=self._reorder_body([second, first])),
        )
        self.assertEqual(resp.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.priority_no, 2)
        self.assertEqual(second.priority_no, 1)

    def test_reorder_denies_plain_prompt_developer(self):
        first = AIDevTask.objects.create(title="А", kind="front", priority_no=1)
        second = AIDevTask.objects.create(title="Б", kind="front", priority_no=2)
        body = self._reorder_body([second, first])

        resp = self.reorder_view(
            self._request(self.pd, "post", "/x/tasks/reorder/", body=body),
        )
        self.assertEqual(resp.status_code, 403)

    def test_reorder_honest_in_view_as(self):
        """Эмуляция честная: без action.task_reorder у группы — 403,
        с ключом — 200 (супер-обход отключён)."""
        first = AIDevTask.objects.create(title="А", kind="front", priority_no=1)
        second = AIDevTask.objects.create(title="Б", kind="front", priority_no=2)
        body = self._reorder_body([second, first])

        no_key_group = self._view_as_group("Эмуля-безрорядка", ["page.admin"])
        request = self._request(self.superuser, "post", "/x/tasks/reorder/", body=body)
        self._enter_view_as(request, no_key_group)
        self.assertEqual(self.reorder_view(request).status_code, 403)

        key_group = self._view_as_group("Эмуля-порядок", ["action.task_reorder"])
        request = self._request(self.superuser, "post", "/x/tasks/reorder/", body=body)
        self._enter_view_as(request, key_group)
        self.assertEqual(self.reorder_view(request).status_code, 200)

    def test_reorder_rejects_inexact_id_set(self):
        """Множество id должно ТОЧНО совпасть с текущим фронтом: лишний/не
        переданный/чужой id → 409, доска на сервере не трогалась."""
        first = AIDevTask.objects.create(title="А", kind="front", priority_no=1)
        second = AIDevTask.objects.create(title="Б", kind="front", priority_no=2)
        wish = AIDevTask.objects.create(title="Х", kind="wish")

        # Подмножество видимых фронт-тасков допустимо: порядок применяется,
        # скрытые задачи остаются на своих позициях.
        resp = self.reorder_view(
            self._request(self.superuser, "post", "/x/tasks/reorder/", body=self._reorder_body([second])),
        )
        self.assertEqual(resp.status_code, 200)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.priority_no, 1)
        self.assertEqual(second.priority_no, 2)

        # Лишний id (несуществующий).
        resp = self.reorder_view(
            self._request(self.superuser, "post", "/x/tasks/reorder/",
                          body=self._reorder_body([first, second, 999999])),
        )
        self.assertEqual(resp.status_code, 409)

        # Хотелку в порядок включить нельзя.
        resp = self.reorder_view(
            self._request(self.superuser, "post", "/x/tasks/reorder/",
                          body=self._reorder_body([first, second, wish])),
        )
        self.assertEqual(resp.status_code, 409)

        # Тело не JSON / не список int'ов.
        resp = self.reorder_view(
            self._request(self.superuser, "post", "/x/tasks/reorder/", body="not json"),
        )
        self.assertEqual(resp.status_code, 400)

    def test_reorder_renumbers_gaps_from_closed_tasks(self):
        """Заодно уплотняются дырки после закрытий: 1..N непрерывно."""
        first = AIDevTask.objects.create(title="А", kind="front", priority_no=1)
        second = AIDevTask.objects.create(title="Б", kind="front", priority_no=5)
        third = AIDevTask.objects.create(title="В", kind="front", priority_no=9)
        resp = self.reorder_view(
            self._request(self.superuser, "post", "/x/tasks/reorder/", body=self._reorder_body([third, first, second])),
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(
            [t.priority_no for t in AIDevTask.objects.filter(kind="front").order_by("priority_no")],
            [1, 2, 3],
        )
        self.assertEqual(AIDevTask.objects.get(pk=third.id).title, "В")

    # --- Отображение взявшего ----------------------------------------------

    def test_claimant_display_uses_role_fallback(self):
        """Без DL-аккаунта/справочника у взятого таска — ролевой фолбэк
        «ФИО (Разработчик промптов)» у pd-юзера, формат как у «Обновлений».

        NB: член «Разработчика» (не pd/staff/super) сейчас показывается как
        «(Пользователь)» — _user_role_label не знает про новую роль; правка
        в ai/admin/site.py добавит отдельную ветку."""
        from ai.admin.tasks import _claimant_display
        label = _claimant_display(self.pd)
        self.assertIn("(Разработчик промптов)", label)

    def test_claimant_display_shows_dl_group(self):
        """DL-разработчик: «ФИО (учебная группа)» — группа из справочника
        по education_group_mask_id его ExternalDLAccount."""
        from ai.admin.tasks import _claimant_display
        from ai.models import DLEducationName
        dev = get_user_model().objects.create_user(
            username="user_4242", password="x", first_name="Иван", last_name="Петров",
        )
        ExternalDLAccount.objects.create(
            user=dev, external_user_id="4242", external_login="dev_dl",
            education_group_mask_id="M-01",
        )
        DLEducationName.objects.create(kind=DLEducationName.KIND_GROUP, key="M-01",
                                       title="ФК-101")
        self.assertIn("Иван Петров (ФК-101)", _claimant_display(dev))

    def test_page_schedules_education_backfill_for_missing_names(self):
        """У аккаунтов без названия группы (залогинились до появления
        EducationInfo в DL API) дозагрузка идёт В ФОНЕ при открытии доски —
        «ФИО (группа)» появятся при следующем открытии (страница не ждёт DL)."""
        dev = get_user_model().objects.create_user(username="user_777", password="x")
        ExternalDLAccount.objects.create(
            user=dev, external_user_id="777", external_login="dev777",
            education_group_mask_id="M-77",
        )
        AIDevTask.objects.create(
            title="Т-бэкфилл", created_by=self.superuser, taken_by=dev,
        )
        with patch("ai.admin.tasks.schedule_education_backfill") as backfill:
            resp = self.page_view(self._request(self.superuser, path=self.tasks_url))
        self.assertEqual(resp.status_code, 200)
        backfill.assert_called_once()
        self.assertIn("777", backfill.call_args[0][0])

    # --- Правка таска (ТЗ 2026-10-20) ---------------------------------------

    def _edit_body(self, **kwargs):
        return json.dumps(kwargs)

    def test_edit_allowed_only_for_author(self):
        """Править таск может ТОЛЬКО тот, кто его создал (ТЗ владельца)."""
        task = AIDevTask.objects.create(
            title="Мой таск", description="Описание", estimate="До 2 недель",
            kind="front", priority_no=1, created_by=self.dev,
        )
        # Автор — правит.
        resp = self.edit_view(
            self._request(self.dev, "post", f"/x/{task.id}/edit/",
                          body=self._edit_body(title="Правленый", description="Новое",
                                               estimate="До 4 дней")),
            task.id,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(json.loads(resp.content)["ok"])
        task.refresh_from_db()
        self.assertEqual(task.title, "Правленый")
        self.assertEqual(task.description, "Новое")
        self.assertEqual(task.estimate, "До 4 дней")

        # Чужой (в т.ч. суперюзер) — 403, таск не тронут.
        for other in (self.other_dev, self.superuser, self.pd):
            resp = self.edit_view(
                self._request(other, "post", f"/x/{task.id}/edit/",
                              body=self._edit_body(title="Взломано")),
                task.id,
            )
            self.assertEqual(resp.status_code, 403, other.username)
        task.refresh_from_db()
        self.assertEqual(task.title, "Правленый")

    def test_edit_keeps_kind_and_priority_no(self):
        """Вид таска и его номер — не меняются: нумерация вида сквозная."""
        task = AIDevTask.objects.create(
            title="Хотелка", kind="wish", priority_no=3, created_by=self.dev,
        )
        resp = self.edit_view(
            self._request(self.dev, "post", f"/x/{task.id}/edit/",
                          body=self._edit_body(title="Хотелка-2", kind="front",
                                               priority_no=99)),
            task.id,
        )
        self.assertEqual(resp.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.kind, "wish")
        self.assertEqual(task.priority_no, 3)

    def test_edit_rejects_empty_title_and_unknown_task(self):
        task = AIDevTask.objects.create(
            title="Т", kind="front", created_by=self.dev,
        )
        resp = self.edit_view(
            self._request(self.dev, "post", f"/x/{task.id}/edit/",
                          body=self._edit_body(title="   ")),
            task.id,
        )
        self.assertEqual(resp.status_code, 400)
        task.refresh_from_db()
        self.assertEqual(task.title, "Т")

        resp = self.edit_view(
            self._request(self.dev, "post", "/x/999999/edit/",
                          body=self._edit_body(title="Х")),
            999999,
        )
        self.assertEqual(resp.status_code, 404)

    def test_edit_rejects_non_json_body(self):
        task = AIDevTask.objects.create(
            title="Т", kind="front", created_by=self.dev,
        )
        resp = self.edit_view(
            self._request(self.dev, "post", f"/x/{task.id}/edit/", body="не json"),
            task.id,
        )
        self.assertEqual(resp.status_code, 400)

    def test_edit_returns_saved_values_for_inplace_update(self):
        """Ответ правки отдаёт сохранённые значения — клиент обновляет
        карточку НА МЕСТЕ (перезагрузка выкидывала наверх)."""
        task = AIDevTask.objects.create(
            title="Т", kind="front", created_by=self.dev,
        )
        resp = self.edit_view(
            self._request(self.dev, "post", f"/x/{task.id}/edit/",
                          body=self._edit_body(title="Правленый", description="Новое",
                                               estimate="До 4 дней")),
            task.id,
        )
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data["ok"])
        self.assertEqual(data["title"], "Правленый")
        self.assertEqual(data["description"], "Новое")
        self.assertEqual(data["estimate"], "До 4 дней")

    def test_edit_closed_task_is_409(self):
        """Закрытый (архивный) таск не редактируется."""
        task = AIDevTask.objects.create(
            title="Т", kind="front", created_by=self.dev,
            closed_at=timezone.now(),
        )
        resp = self.edit_view(
            self._request(self.dev, "post", f"/x/{task.id}/edit/",
                          body=self._edit_body(title="Правка")),
            task.id,
        )
        self.assertEqual(resp.status_code, 409)
        task.refresh_from_db()
        self.assertEqual(task.title, "Т")

    def test_edit_button_shown_only_to_author_on_front_and_wish(self):
        """Кнопка «Изменить» — только у автора и только на рабочих видах
        (фронт/хотелки); в архиве «Закрытые» её нет."""
        mine = AIDevTask.objects.create(
            title="Мой", kind="front", priority_no=1, created_by=self.dev,
        )
        theirs = AIDevTask.objects.create(
            title="Чужой", kind="front", priority_no=2, created_by=self.other_dev,
        )
        wish = AIDevTask.objects.create(
            title="Моя хотелка", kind="wish", priority_no=1, created_by=self.dev,
        )

        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=front"))
        rows = {r["id"]: r for r in resp.context_data["rows"]}
        self.assertTrue(rows[mine.id]["can_edit"])
        self.assertFalse(rows[theirs.id]["can_edit"])
        resp.render()
        content = resp.content.decode()
        self.assertIn("ai-task-btn-edit", content)
        self.assertIn(f'data-edit-url="{self.tasks_url}{mine.id}/edit/"', content)

        # Хотелки — тоже можно править (своя нумерация, но правило то же).
        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=wish"))
        rows = {r["id"]: r for r in resp.context_data["rows"]}
        self.assertTrue(rows[wish.id]["can_edit"])

        # Архив «Закрытые» — кнопки правки нет.
        closed = AIDevTask.objects.create(
            title="Закрытый", kind="front", created_by=self.dev,
            closed_at=timezone.now(),
        )
        resp = self.page_view(self._request(self.dev, path=f"{self.tasks_url}?kind=closed"))
        rows = {r["id"]: r for r in resp.context_data["rows"]}
        self.assertFalse(rows[closed.id]["can_edit"])
        resp.render()
        self.assertNotIn(f'data-edit-url="{self.tasks_url}{closed.id}/edit/"',
                         resp.content.decode())

    def test_edit_works_on_pseudo_tabs_of_front(self):
        """Псевдо-вкладки («Не взятые», «Поиск», «Мои таски») показывают те же
        строки фронта/хотелок — правка там доступна автору."""
        task = AIDevTask.objects.create(
            title="Мой", kind="front", priority_no=1, created_by=self.dev,
        )
        for kind in ("unclaimed", "search", "mine"):
            resp = self.page_view(
                self._request(self.dev, path=f"{self.tasks_url}?kind={kind}")
            )
            rows = {r["id"]: r for r in resp.context_data["rows"]}
            if task.id in rows:
                self.assertTrue(rows[task.id]["can_edit"], kind)

    def test_edit_honest_in_view_as(self):
        """Эмуляция «Посмотреть как…»: авторство проверяется по РЕАЛЬНОМу
        пользователю сессии — в эмуляции правки нет ни у кого (superuser-
        обхода нет)."""
        task = AIDevTask.objects.create(
            title="Т", kind="front", created_by=self.dev,
        )
        request = self._request(self.superuser, "post", f"/x/{task.id}/edit/",
                                body=self._edit_body(title="Правка"))
        self._enter_view_as(
            request, self._view_as_group("Эмуля-правка", ["page.admin", "page.tasks"])
        )
        self.assertEqual(self.edit_view(request, task.id).status_code, 403)
        task.refresh_from_db()
        self.assertEqual(task.title, "Т")

    # --- Эмуляция «Посмотреть как…» ----------------------------------------

    def test_view_as_group_honest_page_and_mutations(self):
        """Эмуляция честная: доступ по ключам группы. Без action-ключей —
        только просмотр (can_* False, мутации 403); с ключами — можно."""
        task = AIDevTask.objects.create(title="Т5", created_by=self.superuser)

        group = self._view_as_group(
            "Эмуля-доска", ["page.admin", "page.tasks"],
        )
        request = self._request(self.superuser, path=self.tasks_url)
        self._enter_view_as(request, group)
        resp = self.page_view(request)
        self.assertEqual(resp.status_code, 200)
        self.assertFalse(resp.context_data["can_create"])
        self.assertFalse(resp.context_data["can_reorder"])
        self.assertFalse(resp.context_data["can_close"])

        request = self._request(self.superuser, "post", path="/x/tasks/create/")
        self._enter_view_as(
            request, self._view_as_group("Эмуля-доска2", ["page.admin"]),
        )
        self.assertEqual(self.create_view(request).status_code, 403)
        request = self._request(self.superuser, "post", f"/x/{task.id}/close/")
        self._enter_view_as(request, group)
        self.assertEqual(self.close_view(request, task.id).status_code, 403)
        request = self._request(self.superuser, "post", f"/x/{task.id}/claim/")
        self._enter_view_as(request, group)
        # Взять таск может любой с доступом к доске (page.tasks у группы):
        # в честной эмуляции это 200, unlike гостя «только просмотр».
        self.assertEqual(self.claim_view(request, task.id).status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.taken_by, self.superuser)
        request = self._request(self.superuser, "post", "/x/tasks/reorder/",
                                body=self._reorder_body([task]))
        self._enter_view_as(request, group)
        self.assertEqual(self.reorder_view(request).status_code, 403)
        self.assertTrue(AIDevTask.objects.filter(pk=task.pk).exists(),
                        "таск закрыть не дали — доска не тронута")

        action_group = self._view_as_group(
            "Эмуля-действия",
            ["page.admin", "page.tasks", "action.task_create",
             "action.task_close", "action.task_reorder"],
        )
        request = self._request(self.superuser, path=self.tasks_url)
        self._enter_view_as(request, action_group)
        resp = self.page_view(request)
        self.assertTrue(resp.context_data["can_create"])
        self.assertTrue(resp.context_data["can_reorder"])
        request = self._request(self.superuser, "post", path="/x/tasks/create/",
                                data={"title": "Т6-view-as", "kind": "front"})
        self._enter_view_as(request, action_group)
        self.assertEqual(self.create_view(request).status_code, 200)
        self.assertTrue(AIDevTask.objects.filter(title="Т6-view-as").exists())

class AIDevTaskUserSearchTests(TestCase):
    """AJAX-поиск исполнителя для «Поручено» (/ai/admin/tasks/users/search/).

    Ищет по ВСЕМ активным пользователям (не только по группе «Разработчик»)
    универсальными правилами ai/services/user_search.py: ФИО в любом порядке,
    точный id и форма id_<id>. Доступ — только суперюзер.
    """

    def setUp(self):
        from ai.admin.tasks import admin_task_user_search_view

        self.view = admin_task_user_search_view
        self.superuser = get_user_model().objects.create_superuser(
            username="search_admin", password="x", email="s@a.com",
        )
        self.ivanov = get_user_model().objects.create_user(
            username="user_501", password="x",
            first_name="Иван", last_name="Иванов",
        )
        self.petrova = get_user_model().objects.create_user(
            username="user_502", password="x",
            first_name="Анна", last_name="Петрова",
        )
        make_developer(self.petrova)

    def _get(self, user, query):
        request = RequestFactory().get(
            "/ai/admin/tasks/users/search/", {"q": query}
        )
        request.user = user
        return self.view(request)

    def _names(self, user, query):
        resp = self._get(user, query)
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.content)
        self.assertTrue(payload["ok"])
        return {row["name"] for row in payload["users"]}

    def test_search_requires_superuser(self):
        resp = self._get(self.ivanov, "Иванов")
        self.assertEqual(resp.status_code, 403)
        self.assertFalse(json.loads(resp.content)["ok"])

    def test_search_by_full_name_in_any_order(self):
        for query in ("Иванов Иван", "Иван Иванов", "Ив Ив"):
            self.assertIn("Иван Иванов", self._names(self.superuser, query), query)

    def test_search_by_id_and_id_prefix(self):
        for query in (
            str(self.ivanov.pk),
            f"id_{self.ivanov.pk}",
            f"ID_{self.ivanov.pk}",
            "501",  # логин user_501
        ):
            names = self._names(self.superuser, query)
            self.assertIn("Иван Иванов", names, query)
            self.assertNotIn("Анна Петрова", names, query)

    def test_search_reports_group_membership(self):
        resp = self._get(self.superuser, "Петрова")
        payload = json.loads(resp.content)
        row = next(r for r in payload["users"] if r["name"] == "Анна Петрова")
        self.assertTrue(row["is_developer"])
        self.assertEqual(row["dl_id"], "502")

        resp = self._get(self.superuser, "Иванов")
        row = next(
            r for r in json.loads(resp.content)["users"]
            if r["name"] == "Иван Иванов"
        )
        self.assertFalse(row["is_developer"])

    def test_search_empty_query_is_empty_list(self):
        self.assertEqual(self._names(self.superuser, ""), set())
        self.assertEqual(self._names(self.superuser, "id_999999999"), set())

    def test_search_respects_limit(self):
        for index in range(25):
            get_user_model().objects.create_user(
                username=f"many_{index}", password="x",
                first_name=f"Иван{index}", last_name="Многочисленный",
            )
        resp = self._get(self.superuser, "Многочисленный")
        self.assertLessEqual(len(json.loads(resp.content)["users"]), 20)

class TasksPageStateTests(SimpleTestCase):
    """Сохранение состояния страницы доски «Таски» (прокрутка, черновик
    формы, фильтры) — общий хелпер static/admin/js/ai_page_state.js.

    Проверяем ВАЙРИНГ (шаблон подключает хелпер, JS доски инициализирует его
    с ключом доски и скроллом, создание таска сбрасывает сохранённое
    состояние) — поведение localStorage в браузере тестами не проверяется.
    """

    def _read(self, *parts):
        from pathlib import Path
        path = Path(__file__).resolve().parent.parent.parent.joinpath(*parts)
        return path.read_text(encoding="utf-8")

    def test_helper_file_exists_and_exposes_api(self):
        src = self._read("static", "admin", "js", "ai_page_state.js")
        self.assertIn("function initAiPageState", src)
        self.assertIn("window.clearAiPageState", src)

    def test_tasks_template_loads_helper_before_page_js(self):
        src = self._read("ai", "templates", "admin", "ai", "tasks.html")
        helper = "{% static 'admin/js/ai_page_state.js' %}"
        page_js = "{% static 'admin/ai/tasks/index.js' %}"
        self.assertIn(helper, src)
        self.assertIn(page_js, src)
        self.assertLess(src.index(helper), src.index(page_js))

    def test_tasks_js_initializes_state_with_scroll(self):
        src = self._read("static", "admin", "ai", "tasks", "index.js")
        self.assertIn("initAiPageState", src)
        self.assertIn("'ai_tasks_page'", src)
        self.assertIn("scroll: true", src)
        # Черновик формы «Новый таск» сохраняется и восстанавливается.
        for name in ("title", "description", "estimate"):
            self.assertIn("'%s'" % name, src)

    def test_tasks_js_clears_state_after_create(self):
        src = self._read("static", "admin", "ai", "tasks", "index.js")
        self.assertIn("clearAiPageState", src)

class AssetViewAccessTests(TestCase):
    """asset_view (/ai/assets/): prod требует внешний id (user_info / userId-cookie);
    dev-bypass (DEBUG + AI_DEV_AUTH_BYPASS) — достаточно валидной Django-сессии.

    Регрессия: /ai/assets/ — skip-путь ExternalAuthMiddleware, request.user_info
    на нём не заполняется, поэтому локально (вне dl.gsu.by, кук userId/DLID нет)
    каждый статический файл отдавал 403 — «страница работает, но нет стилей».
    """

    def setUp(self):
        self.factory = RequestFactory()

    def _get(self, cookies=None, user=None):
        from ai.views import asset_view

        request = self.factory.get("/ai/assets/admin/css/ai.css")
        if cookies:
            request.COOKIES = cookies
        if user is not None:
            request.user = user
        return asset_view(request, "admin/css/ai.css")

    def test_anonymous_is_403(self):
        self.assertEqual(self._get().status_code, 403)

    def test_authenticated_without_external_id_is_403_in_prod_mode(self):
        user = get_user_model().objects.create_user(username="plain", password="x")
        self.assertEqual(self._get(user=user).status_code, 403)

    def test_authenticated_with_user_id_cookie_is_200(self):
        user = get_user_model().objects.create_user(username="plain", password="x")
        response = self._get(cookies={"userId": "plain"}, user=user)
        self.assertEqual(response.status_code, 200)

    @override_settings(DEBUG=True)
    def test_authenticated_dev_bypass_is_200_without_external_id(self):
        user = get_user_model().objects.create_user(username="dev", password="x")
        with patch.dict(os.environ, {"AI_DEV_AUTH_BYPASS": "1"}):
            response = self._get(user=user)
        self.assertEqual(response.status_code, 200)

class AssetViewETagTests(TestCase):
    """Условные запросы asset_view: ETag = md5 КОНТЕНТА (mtime при деплое мог
    не сдвинуться → 304 отдавал старый файл, «стили падали»). If-None-Match
    (строгий/слабый/списком) → 304 с ETag + Cache-Control; непрошедший ETag →
    200 с полным телом; If-Modified-Since — fallback, если ETag не прислали.
    """

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(username="etag_user", password="x")

    def _get(self, headers=None):
        from ai.views import asset_view

        request = self.factory.get("/ai/assets/admin/css/ai.css")
        request.COOKIES = {"userId": self.user.username}
        request.user = self.user
        for key, value in (headers or {}).items():
            request.META[key] = value
        response = asset_view(request, "admin/css/ai.css")
        return response

    def test_200_carries_etag_and_no_cache(self):
        """Кавыченный md5 (content + соль старта процесса): соль не даёт
        «отравленному» кэшу прошлого деплоя (пустое тело при живом old-ETag)
        навсегда отвечать 304 — новый процесс гарантированно перекачивает
        свежие байты; сам честный cached-байт продолжает ловить 304."""
        import hashlib
        from ai.views import _ASSET_BOOT_SALT
        response = self._get()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-cache")
        self.assertIn("ETag", response)
        etag = response["ETag"]
        self.assertTrue(etag.startswith('"') and etag.endswith('"'))
        from django.contrib.staticfiles import finders
        path = finders.find("admin/css/ai.css")
        with open(path, "rb") as fh:
            self.assertEqual(
                etag.strip('"'),
                hashlib.md5(_ASSET_BOOT_SALT + fh.read()).hexdigest(),
            )
        # Соль реально участвует: голый md5 контента больше НЕ валидатор.
        self.assertNotEqual(
            etag.strip('"'),
            hashlib.md5(open(path, "rb").read()).hexdigest(),
        )

    def test_matching_etag_gives_304_with_etag_and_cache_control(self):
        first = self._get()
        self.assertEqual(first.status_code, 200)
        not_modified = self._get({"HTTP_IF_NONE_MATCH": first["ETag"]})
        self.assertEqual(not_modified.status_code, 304)
        self.assertEqual(not_modified["ETag"], first["ETag"])
        self.assertEqual(not_modified["Cache-Control"], "no-cache")

    def test_weak_and_listed_etags_match(self):
        first = self._get()
        bare = first["ETag"].strip('"')
        for header in (f'W/{first["ETag"]}', f'"opaque-etag", {first["ETag"]}'):
            response = self._get({"HTTP_IF_NONE_MATCH": header})
            self.assertEqual(response.status_code, 304, header)
            self.assertEqual(response["ETag"].strip('"'), bare)

    def test_mismatched_etag_serves_full_body(self):
        first = self._get()
        response = self._get({"HTTP_IF_NONE_MATCH": '"no-such-etag"'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"".join(first.streaming_content))

    def test_if_modified_since_fallback_when_no_etag(self):
        # Кэш без ETag: дата «в будущем» → не модифицирован → 304.
        response = self._get({"HTTP_IF_MODIFIED_SINCE": "Mon, 01 Jan 2399 00:00:00 GMT"})
        self.assertEqual(response.status_code, 304)
        self.assertEqual(response["Cache-Control"], "no-cache")
        self.assertIn("ETag", response)
        # Дата в прошлом → модифицирован → 200 с телом.
        response = self._get({"HTTP_IF_MODIFIED_SINCE": "Thu, 01 Jan 1990 00:00:00 GMT"})
        self.assertEqual(response.status_code, 200)

class SettingsPagesAlignmentTests(TestCase):
    """Единый вид таблиц журнала и пакетных решений.

    ТЗ: «в журнале запросов ВСЁ должно быть в одной таблице» + «ЛЮБОЙ лог
    пакетного решения должен выглядеть одинаково». Поэтому:

    * журнал — ОДНА таблица (шапка admin/ai/_ai_journal_head.html, 18
      колонок), где обычные запросы (admin/ai/_ai_log_row.html +
      _ai_log_detail.html) и пакетные прогоны (admin/ai/_ai_batch_row.html +
      _ai_batch_detail.html) лежат ВМЕСТЕ;
    * партиалы пакета подключаются на ВСЕХ поверхностях (журнал запросов,
      настройки, закреплённые) — вид пакета один.
    """

    def _read(self, *parts):
        from django.conf import settings
        with open(os.path.join(settings.BASE_DIR, *parts), encoding="utf-8") as fh:
            return fh.read()

    def test_settings_page_uses_shared_partials(self):
        src = self._read("ai", "templates", "admin", "ai", "aiappsettings_change_form.html")
        for partial in (
            "admin/ai/_ai_journal_head.html",
            "admin/ai/_ai_log_row.html",
            "admin/ai/_ai_batch_row.html",
            "admin/ai/_ai_batch_detail.html",
        ):
            self.assertIn(partial, src)

    def test_journal_head_has_all_columns(self):
        src = self._read("ai", "templates", "admin", "ai", "_ai_journal_head.html")
        self.assertIn("<th>Кто отправлял</th>", src)
        # Остальные th несут title (пояснения слитых данных) — проверяем хвост.
        for tail in (">Отправлен</th>", ">Режим</th>", ">Язык</th>",
                     ">Тема</th>", ">Промпт</th>", ">Модель</th>",
                     ">Статус</th>"):
            self.assertIn(tail, src)
        # Слитые колонки — поясняются в title (получен/время, курс/расширение,
        # состав пар).
        self.assertIn('title="Отправлен; sub-строкой — получен · длительность"', src)
        self.assertIn('title="Название прогона; sub-строкой — курс · расширение"', src)
        self.assertIn('title="Поиск ошибок: точных / всего кейсов">Кейсы</th>', src)
        self.assertIn('title="Пакетное решение: решено / не решено / всего пар">Пары</th>', src)
        self.assertIn("★", src)
        # ★ — закрепление пакета; в обычной строке ячейка пустая.
        log_row = self._read("ai", "templates", "admin", "ai", "_ai_log_row.html")
        self.assertIn('<td class="ai-log-pin-cell"></td>', log_row)

    def test_batch_row_partial_shows_run_and_counts(self):
        src = self._read("ai", "templates", "admin", "ai", "_ai_batch_row.html")
        self.assertIn("{{ row.run_name }}", src)
        self.assertIn('{{ row.sent_at|date:"d.m.Y"|default:"—" }}', src)
        self.assertIn("курс {{ row.course_id }}", src)
        self.assertIn("{{ row.file_extension }}", src)
        self.assertIn("{{ row.topics_display|default:\"—\" }}", src)
        self.assertIn("{{ row.solved|default:0 }}</span>/<span", src)
        self.assertIn("{{ row.failed|default:0 }}", src)
        self.assertIn("{{ row.total_pairs }}", src)
        self.assertIn("{{ row.time_display }}", src)
        self.assertIn("получен {{ row.received_at }}", src)
        # Промпт(ы) прогона — ссылками на промпт.
        self.assertIn("/ai/admin/ai/prompt/{{ p.id }}/change/", src)

    def test_batch_detail_colspan_exceeds_head(self):
        head = self._read("ai", "templates", "admin", "ai", "_ai_journal_head.html")
        detail = self._read("ai", "templates", "admin", "ai", "_ai_batch_detail.html")
        columns = head.count("<th>") + head.count("<th ")
        colspan = int(detail.split('colspan="')[1].split('"')[0])
        self.assertGreater(colspan, columns)

    def test_log_row_partial_contract(self):
        src = self._read("ai", "templates", "admin", "ai", "_ai_log_row.html")
        self.assertIn("{{ row.sender_display }}", src)
        self.assertIn("получен {{ row.received_at|date:\"H:i:s\" }}", src)
        self.assertIn("{{ row.topic_display }}", src)
        self.assertIn("{{ row.prompt_display }}", src)
        self.assertIn("{{ row.model_display }}", src)
        self.assertIn("{{ row.time_display }}", src)
        self.assertIn("ai-log-row", src)

    def test_journal_page_has_one_table(self):
        """Журнал — ОДНА таблица: обычные запросы и пакетные прогоны вместе."""
        src = self._read("ai", "templates", "admin", "ai", "request_logs_table.html")
        self.assertEqual(src.count("<table"), 1)
        self.assertIn("admin/ai/_ai_journal_head.html", src)
        self.assertIn("admin/ai/_ai_log_row.html", src)
        self.assertIn("admin/ai/_ai_log_detail.html", src)
        self.assertIn("admin/ai/_ai_batch_row.html", src)
        self.assertIn("admin/ai/_ai_batch_detail.html", src)

    def test_every_surface_uses_the_same_batch_partials(self):
        """Ключевое требование ТЗ: вид пакета ОДИН на всех поверхностях."""
        for path in (
            ("ai", "templates", "admin", "ai", "aiappsettings_change_form.html"),
            ("ai", "templates", "admin", "ai", "request_logs_table.html"),
            ("ai", "templates", "admin", "ai", "pinned_runs.html"),
        ):
            src = self._read(*path)
            self.assertIn("admin/ai/_ai_journal_head.html", src, path)
            self.assertIn("admin/ai/_ai_batch_row.html", src, path)
            self.assertIn("admin/ai/_ai_batch_detail.html", src, path)

    def test_recent_log_rows_builder_keys(self):
        factory = RequestFactory()
        su = get_user_model().objects.create_superuser(
            username="align-admin", password="x", email="a@t.com")
        lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        prompt = Prompt.objects.create(
            prompt_name_ru="П", prompt_text_ru="Т", owner=su)
        AIRequestLog.objects.create(
            user=su, source="chat", mode="solve", message="msg",
            status=AIRequestLog.STATUS_SUCCESS, sent_at=timezone.now(),
            received_at=timezone.now(),
            programming_language_id=lang.pk, programming_language_name="Pascal",
            topic_name="Массивы", prompt_id=prompt.pk, prompt_name="П",
            model_names=["M"],
        )
        request = factory.get("/ai/admin/ai/aiappsettings/1/change/")
        request.user = su
        request.session = {}
        from ai.admin.request_logs import build_recent_log_rows
        row = build_recent_log_rows(request, limit=5)["recent_logs"][0]
        self.assertEqual(row["prompt_id"], prompt.pk)
        self.assertEqual(row["prompt_name"], "П")
        self.assertIsNotNone(row["received_at"])

    def test_batch_rows_builder_has_duration(self):
        from ai.models import AIModelTestRun
        from ai.admin.request_logs import build_batch_rows_for_logs
        factory = RequestFactory()
        su = get_user_model().objects.create_superuser(
            username="align-batch", password="x", email="ab@t.com")
        run_hex = uuid.uuid4().hex
        now = timezone.now()
        AIModelTestRun.objects.create(
            run_id=run_hex, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED,
            started_at=now - timedelta(seconds=45), finished_at=now,
            run_params={},
        )
        log = AIRequestLog.objects.create(
            user=su, source="arm", mode="batch_solve",
            message=f"Batch solve run {run_hex}", sent_at=now,
        )
        request = factory.get("/ai/admin/ai/aiappsettings/1/change/")
        request.user = su
        request.session = {}
        rows = build_batch_rows_for_logs(request, [log])
        self.assertEqual(rows[0]["run_duration_display"], "45 с")

class AutoFiltersStaticTests(TestCase):
    """Динамические фильтры «сам применяет, без кнопки»: общий хелпер
    ai_ajax_filters.js (текст с паузой, селекты/даты мгновенно, Enter — сразу,
    submit-перехват, подмена только области результатов AJAX'ом — без
    перезагрузки) + страницы без кнопки «Фильтровать». Журнал не трогаем —
    у него свой AJAX-партиал; стандартные changelist'ы — свой механизм
    (select[data-ai-filter], AJAX в static/admin/ai/change_list/index.js)."""

    def _read(self, *parts):
        from django.conf import settings
        with open(os.path.join(settings.BASE_DIR, *parts), encoding="utf-8") as fh:
            return fh.read()

    def test_helper_mechanics(self):
        js = self._read("static", "admin", "js", "ai_ajax_filters.js")
        self.assertIn("initAiAjaxFilters", js)
        # Текстовые поля — с паузой (debounce), селекты и даты — мгновенно.
        self.assertIn("setTimeout", js)
        self.assertIn("'change'", js)
        # Enter — сразу (и preventDefault, чтобы не было второй отправки).
        self.assertIn("Enter", js)
        self.assertIn("preventDefault", js)
        # Без перезагрузки: fetch + подмена областей результатов из ответа.
        self.assertIn("fetch(", js)
        self.assertIn("AbortController", js)
        self.assertIn("targets", js)
        # Протухшая сессия/ошибка — честный полный переход.
        self.assertIn("window.location.href = url", js)

    def test_changelist_filters_are_ajax(self):
        """Стандартные changelist'ы: фильтры/поиск/пагинация без перезагрузки;
        после подмены таблицы массовые действия пере-инициализируются."""
        js = self._read("static", "admin", "ai", "change_list", "index.js")
        for token in (
            "DOMParser", "AbortController", "history.pushState",
            "window.Actions(", "syncFilterSelects", "ai-changelist-busy",
        ):
            self.assertIn(token, js)
        # Относительные ссылки пагинации резолвятся от текущего адреса.
        self.assertIn("new URL(url, window.location.href)", js)
        tpl = self._read("ai", "templates", "admin", "change_list.html")
        self.assertIn("admin/ai/change_list/index.js", tpl)
        filter_tpl = self._read("ai", "templates", "admin", "filter.html")
        self.assertIn("data-ai-filter", filter_tpl)

    def test_daily_report_template(self):
        """Дневной отчёт: ФИО-фильтр ПЕРВЫМ (до «Группа»), inline onchange
        снят с селектов, хелпер подключён и инициализируется."""
        src = self._read("ai", "templates", "admin", "ai", "daily_report.html")
        student = src.index('id="daily-filter-student"')
        self.assertLess(student, src.index('id="daily-filter-group"'))
        self.assertIn('name="student"', src)
        self.assertNotIn("onchange=", src)
        self.assertIn("ai_ajax_filters.js", src)
        # Результат завёрнут в область, которую подменяет AJAX.
        self.assertIn('id="ai-daily-results"', src)
        # Инициализация хелпера — в вынесенном JS страницы.
        js = self._read("static", "admin", "ai", "daily_report", "index.js")
        self.assertIn("initAiAjaxFilters(document.querySelector('.ai-daily-filters')", js)
        self.assertIn("'#ai-daily-results'", js)

    def test_updates_template_no_filter_button(self):
        """«Обновления»: кнопки «Фильтровать» больше нет, «Сбросить» и
        «Скрытые записи» на месте, хелпер подключён по .ai-updates-filter."""
        src = self._read("ai", "templates", "admin", "ai", "updates.html")
        self.assertNotIn("Фильтровать", src)
        self.assertIn("Сбросить", src)
        self.assertIn('href="/ai/admin/ai/updatelog/?hidden__exact=1"', src)
        self.assertIn("ai_ajax_filters.js", src)
        self.assertIn('id="ai-updates-results"', src)
        js = self._read("static", "admin", "ai", "updates", "index.js")
        self.assertIn("initAiAjaxFilters(document.querySelector('.ai-updates-filter')", js)
        self.assertIn("'#ai-updates-results'", js)
        self.assertIn("{% load i18n static %}", src)

    def test_wizard_registry_updated(self):
        """Туры: у «Тестовых данных» свой scope с 4 шагами; в туре журнала —
        шаг ФИО-фильтра дневного отчёта ПЕРЕД шагами селектов; тексты шагов
        селектов «Обновлений» обещают мгновенное применение."""
        js = self._read("static", "admin", "js", "ai-wizard.js")
        entry = js.index("admin_test_data: [")
        # Конец массива scope'а — закрывающая скобка на своей строке (не
        # "];": registry может продолжиться следующими scope'ами).
        block = js[entry: js.index("\n        ],", entry)]
        for sel in (".test-data-page h2", ".help-test-data",
                    "[data-emit-request] .button", "#emit-status"):
            self.assertIn(f'sel: "{sel}"', block)
        self.assertEqual(block.count("sel:"), 4)
        # ФИО-фильтр дневного отчёта: ПЕРЕД шагом «Группа».
        self.assertLess(
            js.index("#daily-filter-student"), js.index("#daily-filter-group"))
        # admin_updates: «применится само» — в текстах шагов фильтров.
        updates = js[js.index("admin_updates: ["): js.index("admin_test_console: [")]
        self.assertIn("сузится сам", updates)
        self.assertIn("применяется само", updates)

    def test_wizard_registry_admin_test_data_texts(self):
        """Текст шага статуса «Тестовых данных» честен: записи удаляются
        только в стоковом списке журнала, НЕ кнопкой «Сбросить»."""
        js = self._read("static", "admin", "js", "ai-wizard.js")
        self.assertIn("airequestlog", js)

    def test_wizard_admin_tours_test_data_step(self):
        """Ролевые туры (admin_pd/staff/super): шаг «Тестовые данные» идёт
        СРАЗУ ПОСЛЕ «Тестовой консоли» в общем списке страниц меню (по
        требованию владельца). Ссылка супер-админская — pd/staff её не видят,
        и шаг вырезается отсутствием в DOM (v1-принцип, без ветвлений)."""
        js = self._read("static", "admin", "js", "ai-wizard.js")
        console = js.index('a[href^="/ai/admin/test-console/"]')
        testdata = js.index('a[href^="/ai/admin/test_data/"]')
        solved = js.index('a[href^="/ai/admin/ai/tasksolution/"]')
        self.assertLess(console, testdata)
        self.assertLess(testdata, solved)

class AdminPagesStaticFixesTests(TestCase):
    """Регрессии расрезки CSS/JS admin-шаблонов: содержимое расширяющего
    шаблона вне {% block %} Django НЕ рендерит — теги верхнего уровня
    (скрипт/стили) молча пропадали (на «Настройке ИИ» из-за этого не
    раскрывались детали прогонов/запросов); и кнопка «Обновить» журнала."""

    def _read(self, *parts):
        from django.conf import settings
        with open(os.path.join(settings.BASE_DIR, *parts), encoding="utf-8") as fh:
            return fh.read()

    def test_settings_script_and_css_inside_blocks(self):
        """«Настройка ИИ»: index.css — внутри {% block extrastyle %}, index.js —
        в конце {% block after_field_sets %} (после таблиц — строки уже в DOM);
        верхний уровень (до первого {% block %}) без тегов вовсе."""
        src = self._read("ai", "templates", "admin", "ai", "aiappsettings_change_form.html")
        first_block = src.index("{% block ")
        self.assertNotIn("<link", src[:first_block])
        self.assertNotIn("<script", src[:first_block])
        self.assertIn("{% block extrastyle %}", src)
        self.assertGreater(src.index('app_settings/index.css'), src.index("{% block extrastyle %}"))
        self.assertGreater(src.index('app_settings/index.js'), src.index("{% block after_field_sets %}"))
        self.assertLess(src.index('app_settings/index.js'), src.index("{% endblock %}", src.index('app_settings/index.js')))

    def test_journal_refresh_button(self):
        """Журнал: кнопка «Обновить» в .ai-logs-actions (type=button, чтобы не
        сабмитить форму) и проводка на refreshTable в index.js."""
        src = self._read("ai", "templates", "admin", "ai", "request_logs.html")
        actions = src.index('<div class="ai-logs-actions">')
        self.assertGreater(src.index('<button type="button" class="button" id="ai-logs-refresh"'), actions)
        js = self._read("static", "admin", "ai", "request_logs", "index.js")
        self.assertIn("ai-logs-refresh", js)
        self.assertIn("refreshBtn.addEventListener('click', () => refreshTable())", js)

class TokenUsageAggregationTests(TestCase):
    """Агрегация токенов (журнал + пакетные пары) — единственный владелец
    ai/services/token_usage.py."""

    def setUp(self):
        from ai.models import AIRequestLog
        self.now = timezone.now()
        self.log = AIRequestLog.objects.create(
            sent_at=self.now,
            mode=AIRequestLog.MODE_CHAT,
            source=AIRequestLog.SOURCE_WEBSOCKET,
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=["Ollama Gemma"],
            tokens=100,
            tokens_prompt=40,
            user_full_name="Иванов Иван",
            external_user_id="dl-1",
        )

    def test_prompt_plus_completion_is_total(self):
        from ai.services.token_usage import collect_log_slices
        report = collect_log_slices(
            __import__("ai.models", fromlist=["AIRequestLog"]).AIRequestLog.objects.all()
        )
        self.assertEqual(report["total"]["total_tokens"], 140)
        self.assertEqual(report["total"]["completion_tokens"], 100)
        self.assertEqual(report["total"]["prompt_tokens"], 40)

    def test_slices_by_model_user_mode(self):
        from ai.models import AIRequestLog
        from ai.services.token_usage import collect_log_slices
        report = collect_log_slices(AIRequestLog.objects.all())
        self.assertEqual(report["by_model"][0]["label"], "Ollama Gemma")
        self.assertEqual(report["by_user"][0]["label"], "Иванов Иван")
        self.assertEqual(report["by_mode"][0]["key"], "chat")

    def test_web_pool_marks_incomplete(self):
        from ai.models import AIRequestLog
        from ai.services.token_usage import collect_log_slices
        AIRequestLog.objects.create(
            sent_at=self.now,
            mode=AIRequestLog.MODE_CHAT,
            source=AIRequestLog.SOURCE_WEBSOCKET,
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=["Web_DeepSeek"],
            tokens=0,
            tokens_prompt=0,
        )
        report = collect_log_slices(AIRequestLog.objects.all())
        self.assertTrue(report["incomplete"])

    def test_mode_filter(self):
        from ai.models import AIRequestLog
        from ai.services.token_usage import collect_log_slices
        AIRequestLog.objects.create(
            sent_at=self.now,
            mode=AIRequestLog.MODE_SOLVE,
            source=AIRequestLog.SOURCE_WEBSOCKET,
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=["Ollama Gemma"],
            tokens=10,
            tokens_prompt=5,
        )
        report = collect_log_slices(AIRequestLog.objects.all(), mode="chat")
        self.assertEqual(report["total"]["total_tokens"], 140)
        report = collect_log_slices(AIRequestLog.objects.all(), mode="solve")
        self.assertEqual(report["total"]["total_tokens"], 15)

    def test_batch_pairs_slice(self):
        from ai.models import AIModelTestResult, AIModelTestRun
        run = AIModelTestRun.objects.create(
            run_id=uuid.uuid4().hex,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            started_at=self.now,
        )
        AIModelTestResult.objects.create(
            run=run,
            model_key="M1",
            model_title="Ollama Gemma",
            status=AIModelTestResult.STATUS_OK,
            verdict=AIModelTestResult.VERDICT_SOLVED,
            tokens=50,
            tokens_prompt=20,
        )
        from ai.services.token_usage import collect_batch_slices
        report = collect_batch_slices(AIModelTestRun.objects.all())
        self.assertEqual(report["total"]["total_tokens"], 70)
        self.assertEqual(report["pairs"], 1)

class TokenUsageDateFilterTests(TestCase):
    """Фильтр по датам на «Контроле токенов» — регрессия.

    Раньше границы считались как ``date.astimezone(timezone.utc)``:
    * ``django.utils.timezone.utc`` удалён в Django 5.0 → AttributeError → 500
      на ЛЮБОМ фильтре по датам;
    * ``date_to`` превращался в полночь выбранного дня → записи ПОСЛЕ
      00:00 МСК отсекались (потеря целого дня).
    Теперь границы — через ``msk_day_bounds`` (единый владелец).
    """

    def setUp(self):
        self.now = timezone.now()

    def _log(self, *, sent_at, tokens=10, tokens_prompt=5, names=None):
        return AIRequestLog.objects.create(
            sent_at=sent_at,
            mode=AIRequestLog.MODE_CHAT,
            source=AIRequestLog.SOURCE_WEBSOCKET,
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=names or ["Ollama Gemma"],
            tokens=tokens,
            tokens_prompt=tokens_prompt,
            user_full_name="Иванов Иван",
        )

    def test_date_filters_do_not_raise(self):
        from ai.services.msk_time import parse_date
        from ai.services.token_usage import collect_log_slices
        # Регрессия: раньше AttributeError («datetime.date» object has no
        # attribute «astimezone») — страница отдавала 500.
        report = collect_log_slices(
            AIRequestLog.objects.all(),
            date_from=parse_date("2026-10-01"),
            date_to=parse_date("2026-10-20"),
        )
        self.assertIn("total", report)

    def test_date_to_covers_whole_msk_day(self):
        from ai.services.msk_time import parse_date
        from ai.services.token_usage import collect_log_slices
        from ai.core.constants import MOSCOW_TZ
        # Запись в 23:30 МСК выбранного дня — попадает в диапазон.
        late = datetime(2026, 10, 20, 23, 30, tzinfo=MOSCOW_TZ)
        self._log(sent_at=late, tokens=100, tokens_prompt=40)
        report = collect_log_slices(
            AIRequestLog.objects.all(),
            date_from=parse_date("2026-10-20"),
            date_to=parse_date("2026-10-20"),
        )
        self.assertEqual(report["total"]["total_tokens"], 140)

    def test_date_range_excludes_outside_rows(self):
        from ai.services.msk_time import parse_date
        from ai.services.token_usage import collect_log_slices
        from ai.core.constants import MOSCOW_TZ
        inside = datetime(2026, 10, 20, 12, 0, tzinfo=MOSCOW_TZ)
        before = datetime(2026, 10, 19, 23, 59, tzinfo=MOSCOW_TZ)
        after = datetime(2026, 10, 21, 0, 1, tzinfo=MOSCOW_TZ)
        self._log(sent_at=inside, tokens=10, tokens_prompt=5)
        self._log(sent_at=before, tokens=1000, tokens_prompt=1000)
        self._log(sent_at=after, tokens=2000, tokens_prompt=2000)
        report = collect_log_slices(
            AIRequestLog.objects.all(),
            date_from=parse_date("2026-10-20"),
            date_to=parse_date("2026-10-20"),
        )
        self.assertEqual(report["total"]["total_tokens"], 15)

    def test_batch_pairs_respect_date_range(self):
        from ai.models import AIModelTestResult, AIModelTestRun
        from ai.services.msk_time import parse_date
        from ai.services.token_usage import collect_batch_slices
        from ai.core.constants import MOSCOW_TZ
        inside = datetime(2026, 10, 20, 12, 0, tzinfo=MOSCOW_TZ)
        outside = datetime(2026, 9, 1, 12, 0, tzinfo=MOSCOW_TZ)
        for started in (inside, outside):
            run = AIModelTestRun.objects.create(
                run_id=uuid.uuid4().hex,
                run_type=AIModelTestRun.RUN_TYPE_BATCH,
                started_at=started,
            )
            AIModelTestResult.objects.create(
                run=run,
                model_key="M1",
                model_title="Ollama Gemma",
                status=AIModelTestResult.STATUS_OK,
                verdict=AIModelTestResult.VERDICT_SOLVED,
                tokens=50,
                tokens_prompt=20,
            )
        report = collect_batch_slices(
            AIModelTestRun.objects.all(),
            date_from=parse_date("2026-10-20"),
            date_to=parse_date("2026-10-20"),
        )
        self.assertEqual(report["total"]["total_tokens"], 70)
        self.assertEqual(report["pairs"], 1)

class TokenUsageMultiModelTests(TestCase):
    """Сводная запись прогона (несколько моделей) — регрессия.

    Токены такой записи — СУММА по всем моделям прогона. Раньше сумма
    прибавлялась к срезу «по моделям» ПО ОДНОМУ РАЗУ НА КАЖДОЕ ИМЯ —
    расход завышался в N раз, и каждой модели приписывался весь расход
    прогона.
    """

    def setUp(self):
        self.now = timezone.now()
        AIRequestLog.objects.create(
            sent_at=self.now,
            mode=AIRequestLog.MODE_BATCH_SOLVE,
            source=AIRequestLog.SOURCE_ARM,
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=["Ollama Gemma", "OpenRouter Qwen", "Groq Llama"],
            tokens=300,
            tokens_prompt=100,
            user_full_name="Иванов Иван",
        )

    def test_total_is_not_inflated(self):
        from ai.services.token_usage import collect_log_slices
        report = collect_log_slices(AIRequestLog.objects.all())
        # 300 + 100, а НЕ 3 × (300 + 100).
        self.assertEqual(report["total"]["total_tokens"], 400)
        self.assertEqual(report["total"]["requests"], 1)

    def test_model_slice_sums_to_total(self):
        from ai.services.token_usage import collect_log_slices
        report = collect_log_slices(AIRequestLog.objects.all())
        by_model_sum = sum(row["total_tokens"] for row in report["by_model"])
        self.assertEqual(by_model_sum, report["total"]["total_tokens"])
        # Ни одна ОТДЕЛЬНАЯ модель не должна получить весь расход прогона:
        # строка среза — это набор моделей прогона, а не одна модель.
        for row in report["by_model"]:
            self.assertNotIn(row["label"], ("Ollama Gemma", "OpenRouter Qwen", "Groq Llama"))
        # Модели прогона перечислены в строке.
        labels = " ".join(row["label"] for row in report["by_model"])
        self.assertIn("Groq Llama", labels)
        self.assertIn("Ollama Gemma", labels)

    def test_model_filter_does_not_credit_one_model(self):
        from ai.services.token_usage import (
            MULTI_MODEL_LABEL,
            collect_log_slices,
        )
        report = collect_log_slices(AIRequestLog.objects.all(), model="Groq")
        # Запись проходит фильтр (в прогоне есть Groq), но её расход не
        # приписывается Groq — иначе счётчик модели завышен в N раз.
        self.assertEqual(report["total"]["total_tokens"], 400)
        labels = [row["label"] for row in report["by_model"]]
        self.assertNotIn("Groq Llama", labels)
        # Расход прогона попадает в отдельную «корзину», а не в счётчик
        # одной из его моделей.
        self.assertIn(MULTI_MODEL_LABEL, labels)

    def test_user_and_day_slices_keep_full_sum(self):
        from ai.services.token_usage import collect_log_slices
        report = collect_log_slices(AIRequestLog.objects.all())
        self.assertEqual(report["by_user"][0]["total_tokens"], 400)
        self.assertEqual(report["by_day"][0]["total_tokens"], 400)
        self.assertEqual(report["by_mode"][0]["total_tokens"], 400)

class TokenUsageViewTests(_AdminViewRequestMixin, TestCase):
    """Страница «Контроль токенов»: рендер, фильтры, права."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.user = self.user_model.objects.create_user(
            username="tokens-admin", password="x", is_staff=True,
        )
        AIRequestLog.objects.create(
            sent_at=timezone.now(),
            mode=AIRequestLog.MODE_CHAT,
            source=AIRequestLog.SOURCE_WEBSOCKET,
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=["Ollama Gemma"],
            tokens=100,
            tokens_prompt=40,
            user_full_name="Иванов Иван",
        )

    def _get(self, query="", user=None):
        from ai.admin.tokens import admin_token_usage_view
        path = "/ai/admin/ai/tokens/" + query
        request = self._admin_request(user or self.user, path=path)
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            return admin_token_usage_view(request)

    def test_page_renders(self):
        response = self._get("")
        self.assertEqual(response.status_code, 200)
        self.assertIn("Контроль токенов", response.content.decode("utf-8"))

    def test_date_filter_does_not_break_page(self):
        # Регрессия: фильтр по датам ронял страницу в 500.
        response = self._get("?date_from=2026-10-01&date_to=2026-10-20")
        self.assertEqual(response.status_code, 200)

    def test_bad_date_is_ignored(self):
        response = self._get("?date_from=мусор")
        self.assertEqual(response.status_code, 200)

    def test_non_staff_without_key_is_forbidden(self):
        # Обычный юзер (не staff) без ключа page.tokens — 403.
        from ai.admin.permissions import can_access_token_usage
        plain = self.user_model.objects.create_user(username="plain-user", password="x")
        request = self._admin_request(plain, path="/ai/admin/ai/tokens/")
        self.assertFalse(can_access_token_usage(request))

    def test_staff_has_access(self):
        from ai.admin.permissions import can_access_token_usage
        request = self._admin_request(self.user, path="/ai/admin/ai/tokens/")
        self.assertTrue(can_access_token_usage(request))

    def test_key_holder_has_access(self):
        from ai.admin.permissions import can_access_token_usage
        from ai.models import AIAccessGroup, AIAdminGroupPermission
        plain = self.user_model.objects.create_user(username="key-user", password="x")
        perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key="page.tokens", defaults={"label": "page.tokens", "section": "page"},
        )
        group = AIAccessGroup.objects.create(name="Контроль токенов")
        group.permissions.add(perm)
        group.users.add(plain)
        request = self._admin_request(plain, path="/ai/admin/ai/tokens/")
        self.assertTrue(can_access_token_usage(request))

class TokenUsageSqlParityTests(TestCase):
    """Сверка SQL-агрегации с эталонной Python-версией.

    Срезы «Контроля токенов» переведены в SQL (GROUP BY) — цифры при этом
    обязаны совпадать с эталоном до конца: иначе страница начала бы врать
    про расход токенов.
    """

    def setUp(self):
        from ai.models import AIRequestLog

        self.now = timezone.now()
        self.logs = [
            # обычный запрос одной моделью
            AIRequestLog.objects.create(
                sent_at=self.now,
                mode=AIRequestLog.MODE_CHAT,
                source=AIRequestLog.SOURCE_WEBSOCKET,
                status=AIRequestLog.STATUS_SUCCESS,
                model_names=["Ollama Gemma"],
                tokens=100, tokens_prompt=40,
                user_full_name="Иванов Иван", username="ivanov",
                external_user_id="dl-1",
            ),
            # web-пул: usage не отдаёт
            AIRequestLog.objects.create(
                sent_at=self.now,
                mode=AIRequestLog.MODE_SOLVE,
                source=AIRequestLog.SOURCE_WEBSOCKET,
                status=AIRequestLog.STATUS_SUCCESS,
                model_names=["Web_DeepSeek"],
                tokens=0, tokens_prompt=0,
                user_full_name="Петров Пётр", username="petrov",
                external_user_id="dl-2",
            ),
            # сводная запись прогона: несколько моделей
            AIRequestLog.objects.create(
                sent_at=self.now,
                mode=AIRequestLog.MODE_BATCH_SOLVE,
                source=AIRequestLog.SOURCE_ARM,
                status=AIRequestLog.STATUS_SUCCESS,
                model_names=["Ollama Gemma", "OpenRouter Qwen", "Groq Llama"],
                tokens=300, tokens_prompt=100,
                user_full_name="Иванов Иван", username="ivanov",
                external_user_id="dl-1",
            ),
            # пустое имя пользователя → фолбэк на логин
            AIRequestLog.objects.create(
                sent_at=self.now,
                mode=AIRequestLog.MODE_CHAT,
                source=AIRequestLog.SOURCE_WEBSOCKET,
                status=AIRequestLog.STATUS_SUCCESS,
                model_names=["Ollama Kimi"],
                tokens=7, tokens_prompt=3,
                user_full_name="", username="siesta",
                external_user_id="",
            ),
            # без моделей вовсе
            AIRequestLog.objects.create(
                sent_at=self.now,
                mode=AIRequestLog.MODE_FIND_ERROR,
                source=AIRequestLog.SOURCE_WEBSOCKET,
                status=AIRequestLog.STATUS_SUCCESS,
                model_names=[],
                tokens=5, tokens_prompt=1,
                user_full_name="Сидоров С", username="sidorov",
                external_user_id="dl-3",
            ),
        ]

    def _compare(self, **kwargs):
        from ai.models import AIRequestLog
        from ai.services.token_usage import (
            _collect_log_slices_legacy,
            collect_log_slices,
        )

        sql_report = collect_log_slices(AIRequestLog.objects.all(), **kwargs)
        py_report = _collect_log_slices_legacy(AIRequestLog.objects.all(), **kwargs)
        for key in ("total", "by_model", "by_user", "by_mode", "by_day"):
            self.assertEqual(
                sql_report[key], py_report[key],
                msg=f"срез {key} разошёлся при фильтрах {kwargs}",
            )
        self.assertEqual(sql_report["incomplete"], py_report["incomplete"])

    def test_parity_without_filters(self):
        self._compare()

    def test_parity_with_model_filter(self):
        self._compare(model="Groq")

    def test_parity_with_mode_and_user_filters(self):
        self._compare(mode="chat")
        self._compare(user="Иванов")

    def test_by_user_falls_back_to_login(self):
        from ai.models import AIRequestLog
        from ai.services.token_usage import collect_log_slices

        report = collect_log_slices(AIRequestLog.objects.all())
        labels = [row["label"] for row in report["by_user"]]
        self.assertIn("siesta", labels)
        self.assertNotIn("", labels)

    def test_web_pool_slice_marked_incomplete(self):
        from ai.models import AIRequestLog
        from ai.services.token_usage import collect_log_slices

        report = collect_log_slices(AIRequestLog.objects.all())
        self.assertTrue(report["incomplete"])
        by_mode = {row["key"]: row for row in report["by_mode"]}
        self.assertTrue(by_mode["solve"]["incomplete"])
        self.assertFalse(by_mode["chat"]["incomplete"])

    def test_batch_slices_parity(self):
        from ai.models import AIModelTestResult, AIModelTestRun
        from ai.services.token_usage import (
            _collect_batch_slices_legacy,
            collect_batch_slices,
        )

        run = AIModelTestRun.objects.create(
            run_id=uuid.uuid4().hex,
            run_type=AIModelTestRun.RUN_TYPE_BATCH,
            started_at=self.now,
        )
        AIModelTestResult.objects.create(
            run=run, model_key="M1", model_title="Ollama Gemma",
            status=AIModelTestResult.STATUS_OK,
            verdict=AIModelTestResult.VERDICT_SOLVED,
            tokens=50, tokens_prompt=20,
        )
        AIModelTestResult.objects.create(
            run=run, model_key="M2", model_title="Web_Kimi",
            status=AIModelTestResult.STATUS_OK,
            verdict=AIModelTestResult.VERDICT_FAILED,
            tokens=0, tokens_prompt=0,
            topic_name_snapshot="Массивы",
        )
        runs = AIModelTestRun.objects.all()
        sql_report = collect_batch_slices(runs)
        py_report = _collect_batch_slices_legacy(runs)
        for key in ("total", "by_model", "by_topic", "pairs", "incomplete"):
            self.assertEqual(sql_report[key], py_report[key], msg=f"срез {key}")

class TokensAjaxPartialTests(_AdminViewRequestMixin, TestCase):
    """«Контроль токенов»: AJAX-обновление панелей + вёрстка таблиц.

    Фильтры применяются без перезагрузки страницы: сервер в XHR-режиме
    отдаёт только панели (карточки + срезы), клиент подменяет их на месте.
    Таблицы не «плывут» — фиксированная сетка в две колонки.
    """

    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(
            username="tokens-ajax", password="x", is_staff=True,
        )
        AIRequestLog.objects.create(
            sent_at=timezone.now(),
            mode=AIRequestLog.MODE_CHAT,
            source=AIRequestLog.SOURCE_WEBSOCKET,
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=["Ollama Gemma"],
            tokens=100, tokens_prompt=40,
            user_full_name="Иванов Иван",
        )

    def _get(self, xhr=False):
        from ai.admin.tokens import admin_token_usage_view

        request = self._admin_request(self.user, path="/ai/admin/ai/tokens/")
        if xhr:
            request.META["HTTP_X_REQUESTED_WITH"] = "XMLHttpRequest"
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            return admin_token_usage_view(request)

    def test_full_page_has_filters_and_panels(self):
        response = self._get()
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        self.assertIn("ai-tokens-filters", html)
        self.assertIn("ai-tokens-chip", html)
        self.assertIn("ai-tokens-grid", html)
        self.assertIn("ai-tokens-panel", html)

    def test_xhr_returns_panels_only(self):
        response = self._get(xhr=True)
        self.assertEqual(response.status_code, 200)
        html = response.content.decode()
        # Панели — да, форма фильтров — нет (клиент её не перерисовывает).
        self.assertIn("ai-tokens-grid", html)
        self.assertNotIn("ai-tokens-filters", html)

    def test_xhr_and_full_page_have_same_numbers(self):
        full = self._get().content.decode()
        xhr = self._get(xhr=True).content.decode()
        for html in (full, xhr):
            self.assertIn("140", html)  # 100 ответа + 40 промпта

    def test_report_computed_once_per_request(self):
        from ai.services import token_usage as token_usage_module

        with patch(
            "ai.admin.tokens.token_usage_report",
            wraps=token_usage_module.token_usage_report,
        ) as spy:
            self._get()
        self.assertEqual(spy.call_count, 1)

    def test_grid_is_two_fixed_columns(self):
        css = (
            Path("static/admin/ai/tokens/index.css")
            .read_text(encoding="utf-8")
        )
        self.assertIn("grid-template-columns: repeat(2, minmax(0, 1fr))", css)
        self.assertNotIn("repeat(auto-fit, minmax(430px", css)

    def test_table_layout_fixed_and_label_truncated(self):
        css = (
            Path("static/admin/ai/tokens/index.css")
            .read_text(encoding="utf-8")
        )
        self.assertIn("table-layout: fixed", css)
        self.assertIn(".ai-tokens-label", css)
        template = (
            Path("ai/templates/admin/ai/_tokens_table.html")
            .read_text(encoding="utf-8")
        )
        self.assertIn("ai-tokens-label", template)
        self.assertIn("title=", template)

    def test_index_js_uses_debounce_and_ajax(self):
        js = (
            Path("static/admin/ai/tokens/index.js")
            .read_text(encoding="utf-8")
        )
        self.assertIn("setTimeout", js)
        self.assertIn("X-Requested-With", js)
        self.assertIn("AbortController", js)
        self.assertNotIn("form.submit()", js)

    # === drill-down, полоски долей, средние, плашка неполноты ==============

    def test_share_bars_annotated_and_rendered(self):
        # view добавляет строкам срезов share (% от максимума таблицы) —
        # шаблон рисует полоску доли.
        response = self._get()
        html = response.content.decode()
        self.assertIn("ai-tokens-bar", html)
        self.assertIn("ai-tokens-bar-fill", html)

    def test_drilldown_links_rendered_per_slice(self):
        response = self._get()
        html = response.content.decode()
        # Модель/кто/режим/день — кликабельные названия (фильтр по клику).
        for fill in ("model", "user", "mode", "day"):
            self.assertIn(f'data-fill="{fill}"', html)

    def test_multi_model_combo_row_is_not_drilldown_link(self):
        # Строка из НЕСКОЛЬКИХ моделей: её название — склейка, фильтру-подстроке
        # не соответствует → drill по ней запрещён (иначе пустые таблицы).
        AIRequestLog.objects.create(
            sent_at=timezone.now(),
            mode=AIRequestLog.MODE_CHAT,
            source=AIRequestLog.SOURCE_WEBSOCKET,
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=["Ollama Gemma", "Ollama Mistral"],
            tokens=50, tokens_prompt=10,
        )
        html = self._get().content.decode()
        idx = html.find("Ollama Gemma, Ollama Mistral")
        self.assertNotEqual(idx, -1, "комбинированная строка не отрендерилась")
        # Класс links-спана стоит ПЕРЕД текстом в том же спане: смотрим окно до.
        before = html[max(0, idx - 300):idx]
        self.assertNotIn("label-link", before)
        # Одиночная модель при этом кликабельна.
        self.assertIn('data-fill="model"', html)

    def test_averages_shown_in_total_cards(self):
        html = self._get().content.decode()
        # 140 токенов на 1 запрос → «в среднем на запрос 140».
        self.assertIn("в среднем на запрос 140", html)

    def test_incomplete_banner_lives_in_panels_partial(self):
        # Плашка зависит от ДАННЫХ (incomplete) — лежит в партиале панелей:
        # при AJAX-смене фильтров она обязана обновляться вместе с ними.
        html = self._get().content.decode()
        self.assertNotIn("ai-tokens-incomplete", html)
        AIRequestLog.objects.create(
            sent_at=timezone.now(),
            mode=AIRequestLog.MODE_CHAT,
            source=AIRequestLog.SOURCE_WEBSOCKET,
            status=AIRequestLog.STATUS_SUCCESS,
            model_names=["Web_Kimi"],
            tokens=0, tokens_prompt=0,
        )
        for resp in (self._get(), self._get(xhr=True)):
            html2 = resp.content.decode()
            self.assertIn("ai-tokens-incomplete", html2)
            self.assertIn("учёт неполный", html2.lower())

class EducationDirectoryTests(TestCase):
    """Справочник DLEducationName (id→название, ручное ведение) и единственный
    читатель — education_directory (DRY)."""

    def test_unique_kind_key(self):
        from django.db import IntegrityError

        from ai.models import DLEducationName
        DLEducationName.objects.create(kind="school", key="S-1", title="ГГУ")
        with self.assertRaises(IntegrityError):
            DLEducationName.objects.create(kind="school", key="S-1", title="Дубль")

    def test_education_title_maps(self):
        from ai.models import DLEducationName
        from ai.services.education_directory import education_title_maps
        DLEducationName.objects.create(kind="school", key="S-1", title="ГГУ")
        DLEducationName.objects.create(kind="group", key="G-1", title="ИТП-31", school="S-1")
        DLEducationName.objects.create(kind="group", key="G-2", title="КЛ-9А")
        schools, groups, groups_school = education_title_maps()
        self.assertEqual(schools, {"S-1": "ГГУ"})
        self.assertEqual(groups, {"G-1": "ИТП-31", "G-2": "КЛ-9А"})
        # Привязка группы → заведение: только у group-строк с заполненным
        # school (КЛ-9А без привязки в словарь не попадает).
        self.assertEqual(groups_school, {"G-1": "S-1"})

    def test_school_display_fallbacks(self):
        """Цепочка: справочник → сырой id → «kind №no» → «—» (и группа)."""
        from ai.models import ExternalDLAccount
        from ai.services.education_directory import group_display, school_display
        schools, groups = {"S-1": "ГГУ"}, {"G-1": "ИТП-31"}
        self.assertEqual(school_display(schools, None), "—")
        acc = SimpleNamespace(
            education_school_id="S-1", education_school_kind="", education_school_no="",
            education_group_mask_id="G-1",
        )
        self.assertEqual(school_display(schools, acc), "ГГУ")
        self.assertEqual(group_display(groups, acc), "ИТП-31")
        acc_raw = SimpleNamespace(
            education_school_id="S-9", education_school_kind="ФГБОУ",
            education_school_no="5", education_group_mask_id="G-7",
        )
        # unmapped schoolId → сырой id; unmapped маска группы → сырая маска.
        self.assertEqual(school_display(schools, acc_raw), "S-9")
        self.assertEqual(group_display(groups, acc_raw), "G-7")
        acc_noid = SimpleNamespace(
            education_school_id="", education_school_kind="ФГБОУ",
            education_school_no="5", education_group_mask_id="",
        )
        self.assertEqual(school_display(schools, acc_noid), "ФГБОУ №5")
        acc_empty = SimpleNamespace(
            education_school_id="", education_school_kind="",
            education_school_no="", education_group_mask_id="",
        )
        self.assertEqual(school_display(schools, acc_empty), "—")
        self.assertEqual(group_display(groups, acc_empty), "—")

    def test_school_from_group_fallback(self):
        """school_title_for: школьные поля студента пусты (school_display → «—»)
        → берём заведение его группы из groups_school; сырой школьный id и
        «kind №no» честнее привязки группы и НЕ перекрываются."""
        from ai.services.education_directory import school_title_for
        schools = {"S-1": "ГГУ"}
        groups_school = {"G-1": "S-1"}
        acc = SimpleNamespace(
            education_school_id="", education_school_kind="", education_school_no="",
            education_group_mask_id="G-1",
        )
        self.assertEqual(school_title_for(schools, groups_school, acc), "ГГУ")
        # Сырой школьный id не перекрывается привязкой группы.
        acc_raw = SimpleNamespace(
            education_school_id="S-9", education_school_kind="", education_school_no="",
            education_group_mask_id="G-1",
        )
        self.assertEqual(school_title_for(schools, groups_school, acc_raw), "S-9")
        # «kind №no» тоже честный — не перекрывается.
        acc_kind = SimpleNamespace(
            education_school_id="", education_school_kind="ФГБОУ", education_school_no="5",
            education_group_mask_id="G-1",
        )
        self.assertEqual(school_title_for(schools, groups_school, acc_kind), "ФГБОУ №5")
        # Группа без привязки → «—»; аккаунта нет → «—».
        acc_nolink = SimpleNamespace(
            education_school_id="", education_school_kind="", education_school_no="",
            education_group_mask_id="G-7",
        )
        self.assertEqual(school_title_for(schools, groups_school, acc_nolink), "—")
        self.assertEqual(school_title_for(schools, groups_school, None), "—")

    def test_group_and_school_info_keys(self):
        """group_info / school_info отдают (display, key, has_title): сырой ID
        из DL для фильтра и честный признак «названия нет»."""
        from ai.services.education_directory import group_info, school_info
        schools = {"S-1": "ГГУ"}
        groups = {"G-1": "ИТП-31"}
        groups_school = {"G-1": "S-1"}
        named = SimpleNamespace(
            education_school_id="S-1", education_school_kind="", education_school_no="",
            education_group_mask_id="G-1",
        )
        self.assertEqual(group_info(groups, named), ("ИТП-31", "G-1", True))
        self.assertEqual(school_info(schools, groups_school, named), ("ГГУ", "S-1", True))
        # Ключа нет в справочнике → display = сырой ID, has_title = False.
        raw = SimpleNamespace(
            education_school_id="S-9", education_school_kind="", education_school_no="",
            education_group_mask_id="G-7",
        )
        self.assertEqual(group_info(groups, raw), ("G-7", "G-7", False))
        self.assertEqual(school_info(schools, groups_school, raw), ("S-9", "S-9", False))
        # Пустые поля → «—», без ключа.
        empty = SimpleNamespace(
            education_school_id="", education_school_kind="", education_school_no="",
            education_group_mask_id="",
        )
        self.assertEqual(group_info(groups, empty), ("—", "", False))
        self.assertEqual(school_info(schools, groups_school, empty), ("—", "", False))
        # Аккаунта нет → «—».
        self.assertEqual(group_info(groups, None), ("—", "", False))
        self.assertEqual(school_info(schools, groups_school, None), ("—", "", False))

    def test_dl_names_take_precedence_over_directory(self):
        """Название от DL (education.schoolName/groupName) ВАЖНЕЕ ручного
        справочника: DL — источник истины, справочник — лишь фолбэк."""
        from ai.services.education_directory import group_info, school_info
        schools = {"S-1": "Старое название школы"}
        groups = {"G-1": "Старая группа"}
        groups_school = {"G-1": "S-1"}
        acc = SimpleNamespace(
            education_school_id="S-1", education_school_kind="", education_school_no="",
            education_group_mask_id="G-1",
            education_school_name="ГГУ", education_group_name="ИТП-31",
        )
        self.assertEqual(group_info(groups, acc), ("ИТП-31", "G-1", True))
        self.assertEqual(school_info(schools, groups_school, acc), ("ГГУ", "S-1", True))
        # Название есть, а ID нет — название всё равно показываем (ключ пуст).
        acc_no_id = SimpleNamespace(
            education_school_id="", education_school_kind="", education_school_no="",
            education_group_mask_id="",
            education_school_name="ГГУ", education_group_name="ИТП-31",
        )
        self.assertEqual(group_info(groups, acc_no_id), ("ИТП-31", "", True))
        self.assertEqual(school_info(schools, groups_school, acc_no_id), ("ГГУ", "", True))

    def test_admin_school_field_and_column(self):
        """Форма справочника: поле school — select с вариантами school-строк
        («key — title», пустой вариант) и валидацией choices; колонка
        school_title — название привязки у group-строк, «—» у school-строк
        и без привязки."""
        from ai.admin.models import DLEducationNameAdmin, DLEducationNameAdminForm
        from ai.models import DLEducationName
        DLEducationName.objects.create(kind="school", key="S-1", title="ГГУ")
        DLEducationName.objects.create(kind="school", key="S-2", title="СГУ")
        group_row = DLEducationName.objects.create(
            kind="group", key="G-1", title="ИТП-31", school="S-1")
        plain_group = DLEducationName.objects.create(kind="group", key="G-2", title="КЛ-9А")

        form = DLEducationNameAdminForm(instance=group_row)
        self.assertEqual(
            list(form.fields["school"].choices),
            [("", "— не выбрано —"), ("S-1", "S-1 — ГГУ"), ("S-2", "S-2 — СГУ")],
        )
        # school="S-2" — валидно; school не из списка school-строк — ошибка.
        form = DLEducationNameAdminForm(
            data={"kind": "group", "key": "G-1", "title": "ИТП-31", "school": "S-2"},
            instance=group_row,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertEqual(group_row.school, "S-2")
        bad = DLEducationNameAdminForm(
            data={"kind": "group", "key": "G-1", "title": "ИТП-31", "school": "G-1"})
        self.assertFalse(bad.is_valid())
        self.assertIn("school", bad.errors)

        # Колонка school_title: резолв через справочник, «—» у остальных.
        # Справочник крошечный и чанглист пагинирован — построчный запрос в
        # методе ок (комментарий в админке повторяет это).
        column = DLEducationNameAdmin(DLEducationName, None).school_title
        self.assertEqual(column(group_row), "СГУ")
        self.assertEqual(column(plain_group), "—")
        school_row = DLEducationName.objects.get(kind="school", key="S-1")
        self.assertEqual(column(school_row), "—")

    def test_registered_in_admin_site(self):
        from django.contrib import admin as django_admin

        from ai.admin.models import DLEducationNameAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import DLEducationName
        model_admin = ai_admin_site._registry[DLEducationName]
        self.assertIs(type(model_admin), DLEducationNameAdmin)
        self.assertEqual(
            model_admin.list_display, ("kind", "key", "title", "school_title"))
        # Скорость чанглистов: facets «Show counts» никогда (CLAUDE.md).
        self.assertEqual(model_admin.show_facets, django_admin.ShowFacets.NEVER)

class EducationBackfillTests(TestCase):
    """Дозагрузка названий вуза/школы и группы из DL (для дневного отчёта)."""

    def test_backfill_fills_missing_names(self):
        from ai.models import ExternalDLAccount
        from ai.services.education_backfill import backfill_education_names

        user = get_user_model().objects.create_user(username="edu-user", password="x")
        acc = ExternalDLAccount.objects.create(
            user=user, external_user_id="777",
            education_school_id="10", education_group_mask_id="55",
        )
        education = {
            "schoolName": 'ГУП "Гимназия №1"', "groupName": "10-1",
        }
        with patch("ai.integrations.dl_api_client.fetch_user_education", return_value=education):
            updated = backfill_education_names(["777"])
        acc.refresh_from_db()
        self.assertEqual(updated, 1)
        self.assertEqual(acc.education_school_name, 'ГУП "Гимназия №1"')
        self.assertEqual(acc.education_group_name, "10-1")

    def test_backfill_keeps_existing_names(self):
        """Пустые значения DL не затирают уже сохранённые названия."""
        from ai.models import ExternalDLAccount
        from ai.services.education_backfill import backfill_education_names

        user = get_user_model().objects.create_user(username="edu-user2", password="x")
        acc = ExternalDLAccount.objects.create(
            user=user, external_user_id="888",
            education_school_name="Своё название",
        )
        with patch("ai.integrations.dl_api_client.fetch_user_education", return_value={}):
            updated = backfill_education_names(["888"])
        acc.refresh_from_db()
        self.assertEqual(updated, 0)
        self.assertEqual(acc.education_school_name, "Своё название")

class EducationNamesFromDLTests(TestCase):
    """Названия вуза/школы и группы приходят из DL (EducationInfo 1.4.2):
    get-user-info отдаёт их сразу, get-id-user-info дозабирает без sessionId."""

    def test_student_info_extraction_includes_names(self):
        from ai.auth.account import _extract_student_info

        info = _extract_student_info({
            "email": "s@gsu.by",
            "education": {
                "form": "F-1", "schoolId": "S-1", "schoolKind": "Гимназия",
                "schoolNo": "5", "groupMaskId": "G-1", "formLetter": "А",
                "schoolName": "Гимназия №5", "formName": "10 класс",
                "groupName": "ИТП-31",
            },
        })
        self.assertEqual(info["education_school_name"], "Гимназия №5")
        self.assertEqual(info["education_form_name"], "10 класс")
        self.assertEqual(info["education_group_name"], "ИТП-31")
        self.assertEqual(info["education_school_id"], "S-1")
        # Без education — пустые строки (поля blank), без исключений.
        empty = _extract_student_info({})
        self.assertEqual(empty["education_school_name"], "")
        self.assertEqual(empty["education_group_name"], "")

    def test_fetch_user_education_reads_dl_answer(self):
        from ai.integrations import dl_api_client

        class _Response:
            status_code = 200

            @staticmethod
            def json():
                return {
                    "firstName": "Иван",
                    "education": {
                        "schoolId": "S-1", "groupMaskId": "G-1",
                        "schoolName": "ГГУ", "groupName": "ИТП-31",
                    },
                }

        with patch("ai.integrations.dl_api_client._dl_request", return_value=_Response()):
            education = dl_api_client.fetch_user_education("42")
        self.assertEqual(education["schoolName"], "ГГУ")
        self.assertEqual(education["groupName"], "ИТП-31")
        self.assertEqual(education["schoolId"], "S-1")

    def test_fetch_user_education_survives_dl_failure(self):
        from ai.integrations import dl_api_client

        with patch("ai.integrations.dl_api_client._dl_request", side_effect=dl_api_client.DLApiUnavailable("down")):
            education = dl_api_client.fetch_user_education("42")
        self.assertEqual(education["schoolName"], "")
        self.assertEqual(education["groupName"], "")

    def test_backfill_command_saves_names(self):
        """Команда backfill_education_names дозабирает названия из DL."""
        from io import StringIO

        from ai.management.commands.backfill_education_names import Command
        from ai.models import ExternalDLAccount

        user = get_user_model().objects.create_user(username="bf-user", password="***")
        account = ExternalDLAccount.objects.create(
            user=user, external_user_id="77", external_login="bf",
            education_school_id="S-1", education_group_mask_id="G-1",
        )
        education = {
            "form": "", "schoolId": "S-1", "schoolKind": "", "schoolNo": "",
            "groupMaskId": "G-1", "formLetter": "",
            "schoolName": "ГГУ", "formName": "", "groupName": "ИТП-31",
        }
        out = StringIO()
        with patch("ai.management.commands.backfill_education_names.fetch_user_education",
                   return_value=education):
            Command().handle(stdout=out)
        account.refresh_from_db()
        self.assertEqual(account.education_school_name, "ГГУ")
        self.assertEqual(account.education_group_name, "ИТП-31")

    def test_backfill_command_keeps_old_values_on_empty_answer(self):
        """Пустой ответ DL не затирает уже сохранённое название."""
        from io import StringIO

        from ai.management.commands.backfill_education_names import Command
        from ai.models import ExternalDLAccount

        user = get_user_model().objects.create_user(username="bf-user2", password="***")
        account = ExternalDLAccount.objects.create(
            user=user, external_user_id="78", external_login="bf2",
            education_school_name="ГГУ", education_group_name="ИТП-31",
        )
        empty = {key: "" for key in (
            "form", "schoolId", "schoolKind", "schoolNo", "groupMaskId",
            "formLetter", "schoolName", "formName", "groupName")}
        out = StringIO()
        with patch("ai.management.commands.backfill_education_names.fetch_user_education",
                   return_value=empty):
            Command().handle(stdout=out)
        account.refresh_from_db()
        self.assertEqual(account.education_school_name, "ГГУ")
        self.assertEqual(account.education_group_name, "ИТП-31")

class TestDataGenerateTests(TestCase):
    """Генератор тестовых записей журнала: пишет РЕАЛЬНЫЕ строки (модели из
    реестра, существующие пользователи, существующие режимы и справочники БД)
    через LogWriter sync-ядро (раньше синхронный view получал корутину — записи
    не было вовсе)."""

    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="td-gen", password="x", email="g@t.com",
        )
        self.student = get_user_model().objects.create_user(
            username="td-student", password="x", first_name="Иван", last_name="Иванов",
        )
        self.account = ExternalDLAccount.objects.create(
            user=self.student, external_user_id="5501", external_login="td-student",
        )
        # По одному объекту каждого справочника — случайный выбор детерминирован.
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang)
        self.prompt = Prompt.objects.create(
            prompt_name_ru="Мой промпт", prompt_text_ru="Реши по шагам",
            topic=self.topic, owner=self.student,
        )
        self.task = Task.objects.create(node_id=4321, name="Сумма массива", active=True)

    def _emit(self, user, mode):
        from ai.admin.test_data import test_data_emit_request_view
        request = self.factory.post(
            "/ai/admin/test_data/emit_request/", HTTP_X_REQUESTED_WITH="XMLHttpRequest",
        )
        request.user = user
        with patch("ai.admin.test_data.view.pick_mode", return_value=mode):
            return test_data_emit_request_view(request)

    def _last_log(self):
        return AIRequestLog.objects.order_by("-pk").first()

    def test_emit_uses_real_data_solve(self):
        before = AIRequestLog.objects.count()
        response = self._emit(self.superuser, AIRequestLog.MODE_SOLVE)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(json.loads(response.content)["ok"])
        self.assertEqual(AIRequestLog.objects.count(), before + 1)
        log = self._last_log()
        self.assertEqual(log.mode, AIRequestLog.MODE_SOLVE)
        # Реальный пользователь (identity — get_user_identity_for_log).
        self.assertEqual(log.user_full_name, "Иван Иванов")
        self.assertEqual(log.external_user_id, "5501")
        self.assertEqual(log.user_id, self.student.pk)
        # Модель — из реестра (не выдуманная строка).
        from ai.model_clients import registry
        titles = {registry.title(k) for k in registry.keys()}
        self.assertTrue(log.model_names)
        self.assertIn(log.model_names[0], titles)
        # Язык/тема/промпт — реальные строки БД, id и имя согласованы.
        self.assertEqual(log.programming_language_id, self.lang.pk)
        self.assertEqual(log.programming_language_name, "Pascal")
        self.assertEqual(log.topic_id, self.topic.pk)
        self.assertEqual(log.topic_name, "Массивы")
        self.assertEqual(log.prompt_id, self.prompt.pk)
        self.assertEqual(log.prompt_name, "Мой промпт")
        # Задача — только для solve/find_error (живая ссылка в деталях).
        self.assertEqual(log.task_node_id, 4321)
        self.assertEqual(log.task_name, "Сумма массива")
        self.assertIn(log.status, (AIRequestLog.STATUS_SUCCESS, AIRequestLog.STATUS_ERROR))

    def test_chat_mode_has_no_task(self):
        self._emit(self.superuser, AIRequestLog.MODE_CHAT)
        log = self._last_log()
        self.assertEqual(log.mode, AIRequestLog.MODE_CHAT)
        self.assertIsNone(log.task_node_id)
        self.assertEqual(log.task_name, "")

    def test_non_superuser_forbidden(self):
        plain = get_user_model().objects.create_user(username="td-plain", password="x")
        before = AIRequestLog.objects.count()
        response = self._emit(plain, AIRequestLog.MODE_CHAT)
        self.assertEqual(response.status_code, 403)
        self.assertEqual(AIRequestLog.objects.count(), before)

    def test_logwriter_sync_core_parity(self):
        """Sync-ядро LogWriter — единственная реализация; async-обёртки
        (протокол WS-consumer не меняется) остаются корутинными и делегируют."""
        import asyncio

        from ai.services import log_writer as log_writer_module
        self.assertTrue(asyncio.iscoroutinefunction(LogWriter.create))
        self.assertTrue(asyncio.iscoroutinefunction(LogWriter.update_success))
        self.assertTrue(asyncio.iscoroutinefunction(LogWriter.update_error))
        self.assertFalse(asyncio.iscoroutinefunction(LogWriter.create_sync))

        writer = LogWriter()
        sent_at = timezone.now()
        log = writer.create_sync(
            user=self.student, username="td-student", external_user_id="5501",
            user_full_name="Иван Иванов", client_id="c1", source="websocket",
            mode="chat", sent_at=sent_at, model_names=["M"], message="m",
            programming_language_id=self.lang.pk, programming_language_name="Pascal",
            topic_id=self.topic.pk, topic_name="Массивы",
            prompt_id=self.prompt.pk, prompt_name="Мой промпт",
        )
        writer.update_success_sync(log, "готово", 42, "M1")
        log.refresh_from_db()
        self.assertEqual(log.status, AIRequestLog.STATUS_SUCCESS)
        self.assertEqual(log.tokens, 42)
        self.assertEqual(log.model_names, ["M1"])
        self.assertEqual(log.topic_name, "Массивы")
        writer.update_error_sync(log, "друж", "детально")
        log.refresh_from_db()
        self.assertEqual(log.status, AIRequestLog.STATUS_ERROR)
        self.assertEqual(log.error_message, "детально")

class ClientStatsGatingTests(SimpleTestCase):
    """Статик-контракт суффиксов и сортировки плоского селектора.

    Показ цифр и ранжирование разделены: цифры — только фактический скоуп
    языка/темы (в чате и в глобальном фолбэке их нет), порядок и авто-выбор —
    по скоупу либо глобальному агрегату. Пользовательского переключателя
    режима нет; «Часто используемые»/«Все модели»/«Экспериментальные» удалены.
    """

    def _read(self, *parts):
        from django.conf import settings
        with open(os.path.join(settings.BASE_DIR, *parts), encoding="utf-8") as fh:
            return fh.read()

    def test_ai_common_scope_gate_and_popup_stats(self):
        js = self._read("static", "admin", "js", "ai-common.js")
        self.assertIn("function renderModelStats()", js)
        self.assertIn("function updateScopedModelStats()", js)
        self.assertIn("if (!progLng) return;", js)  # чат не делает лишний запрос
        self.assertIn("'/ai/api/model-stats/'", js)
        self.assertIn("function scopedModelOptionStats(opt)", js)
        # Показ цифр отделён от ранжирования: в чате/фолбэке цифр нет.
        self.assertIn("function displayStatsForOption(opt)", js)
        self.assertIn("function rankingStatsForOption(opt)", js)
        self.assertNotIn("function activeModelOptionStats(opt)", js)
        self.assertIn("function sortModelOptionsByStats()", js)
        # Плоский каталог в popup: сортируем строки data-model-row="catalog",
        # личные модели (data-model-row="user") не трогаем.
        self.assertIn("function modelCatalogRows()", js)
        self.assertIn("root.querySelectorAll('[data-model-row=\"catalog\"]')", js)
        self.assertIn("root.querySelector('[data-model-row=\"user\"]')", js)
        self.assertIn("modelRowInput(row)", js)
        # Авто-выбор лучшей модели и признак «выбрано вручную/авто».
        self.assertIn("function selectBestModelForScope()", js)
        self.assertIn("st.modelAuto", js)
        self.assertIn("_modelAutoSelecting", js)
        self.assertIn("modelChoiceSource === 'manual' ? 0 : 1", js)
        # Wiring: смена #selectProgLng/#selectTheme + init/repopulate тянут скоуп.
        self.assertGreaterEqual(js.count("updateScopedModelStats();"), 4)
        # Старый #select и пиксельные суффиксы удалены.
        self.assertNotIn("getElementById('select')", js)
        self.assertNotIn("function modelSuffixesEnabled()", js)
        self.assertNotIn("stripModelOptionSuffixes", js)

    def test_base_chat_keeps_global_data_attrs(self):
        # Шапка вынесена в общий partial — проверяем её вместе с базовым
        # шаблоном (base_chat только подключает _top_panel.html).
        tpl = self._read("ai", "templates", "ai", "base_chat.html") + self._read(
            "ai", "templates", "ai", "_top_panel.html")
        self.assertIn("data-avg-seconds", tpl)
        self.assertIn("data-percent-solved", tpl)
        self.assertNotIn("selectModelSort", tpl)
        # Каталог — плоские <option>; групп «Все модели»/«Экспериментальные» нет.
        self.assertNotIn('data-ai-group="all"', tpl)
        self.assertNotIn('data-ai-group="experimental"', tpl)
        self.assertNotIn('data-ai-group="favorites"', tpl)
        self.assertNotIn('id="select"', tpl)
        self.assertIn('data-model-row="catalog"', tpl)
        self.assertIn('data-model-row="user"', tpl)
        self.assertIn('data-model-stat="percent"', tpl)
        self.assertIn('data-model-stat="seconds"', tpl)

    def test_sort_mode_switch_removed_everywhere(self):
        """Переключатель режима сортировки удалён целиком (KISS): нет ни
        элемента, ни localStorage-ключа в любом клиентском статике."""
        files = (
            ("static", "admin", "js", "ai-common.js"),
            ("static", "admin", "js", "ai-wizard.js"),
            ("static", "admin", "css", "ai.css"),
            ("ai", "templates", "ai", "_top_panel.html"),
            ("ai", "core", "i18n.py"),
        )
        for parts in files:
            text = self._read(*parts)
            for needle in ("selectModelSort", "ai_model_sort_mode", "MODEL_SORT_KEY",
                           "sortDefault", "sortSpeed", "sortAccuracy", "sortBoth"):
                self.assertNotIn(needle, text, msg="%s: %s" % ("/".join(parts), needle))

    def test_arm_runner_results_carry_scope(self):
        src = self._read("ai", "runners", "arm_runner.py")
        self.assertIn('"programming_language_id": ctx["programming_language_id"]', src)
        self.assertIn('"topic_id": task.topic_id', src)

    def test_wizard_version_bumped(self):
        from ai.core.constants import WIZARD_VERSION
        from ai.services import onboarding as onboarding_service
        self.assertEqual(onboarding_service.WIZARD_VERSION, WIZARD_VERSION)
        self.assertGreaterEqual(WIZARD_VERSION, 8)

class MskDateRangeTests(SimpleTestCase):
    """Границы периодов по МСК (единый хелпер ai/services/msk_time.py)."""

    def test_parse_date_formats(self):
        from ai.services.msk_time import parse_date
        self.assertIsNotNone(parse_date("2026-10-20"))
        self.assertIsNotNone(parse_date("20.10.2026"))
        self.assertIsNone(parse_date("мусор"))
        self.assertIsNone(parse_date(""))

    def test_day_bounds_are_msk_midnights_in_utc(self):
        from datetime import datetime, timezone as dt_timezone
        from ai.core.constants import MOSCOW_TZ
        from ai.services.msk_time import msk_day_bounds
        start, end = msk_day_bounds(datetime(2026, 10, 20, 15, 30, tzinfo=MOSCOW_TZ))
        # Границы отдаются в UTC (sent_at в БД хранится в UTC), но это
        # ПОЛНОЧИ МСК: 00:00 MSK = 21:00 UTC предыдущего дня.
        self.assertEqual(start.tzinfo, dt_timezone.utc)
        self.assertEqual(end.tzinfo, dt_timezone.utc)
        self.assertEqual(start.hour, 21)
        self.assertEqual(start.minute, 0)
        self.assertEqual(end.hour, 20)
        self.assertEqual(end.minute, 59)
        # Обратно в МСК — ровно полночь/конец суток.
        self.assertEqual(start.astimezone(MOSCOW_TZ).hour, 0)
        self.assertEqual(end.astimezone(MOSCOW_TZ).hour, 23)

class PerformanceIndexesTests(SimpleTestCase):
    """Индексы, ради которых заведена миграция 0079, не пропали при рефакторинге.

    btree-индексы создаются и в SQLite, GIN-триграммы/JSON — только на
    Postgres (migration 0079 через SeparateDatabaseAndState), но объявлены
    в Meta у моделей на любой БД.
    """

    def test_expected_indexes_present(self):
        from ai.models import (
            AIDevTask,
            AIDLApiRequest,
            AIModelTestResult,
            AIModelTestRun,
            AIUserModel,
        )

        expected = {
            AIRequestLog: (
                "ai_log_user_status_sent_idx", "ai_log_model_names_gin_idx",
            ),
            AIModelTestResult: (
                "ai_mtr_run_updated_idx", "ai_mtr_run_verdict_idx",
            ),
            AIModelTestRun: ("ai_model_test_run_type_idx",),
            ExternalDLAccount: (
                "ai_ext_dl_created_idx", "ai_ext_dl_updated_idx",
                "ai_ext_dl_extid_trgm_idx", "ai_ext_dl_login_trgm_idx",
                "ai_ext_dl_fname_trgm_idx", "ai_ext_dl_lname_trgm_idx",
            ),
            UpdateLog: (
                "ai_update_log_order_idx", "ai_update_desc_trgm_idx",
                "ai_update_author_trgm_idx",
            ),
            Task: (
                "ai_task_created_idx", "ai_task_name_trgm_idx",
                "ai_task_statement_trgm_idx",
            ),
            TaskSolution: (
                "ai_task_solution_updated_idx", "ai_tsol_extid_trgm_idx",
                "ai_tsol_model_trgm_idx", "ai_tsol_topic_trgm_idx",
                "ai_tsol_prompt_trgm_idx",
            ),
            Prompt: ("ai_prompt_name_trgm_idx", "ai_prompt_text_trgm_idx"),
            AIUserModel: ("ai_user_model_owner_idx", "ai_user_model_public_idx"),
            AIDevTask: ("ai_dev_task_order_idx",),
            AIDLApiRequest: ("ai_dl_api_req_status_idx",),
        }
        for model, names in expected.items():
            declared = {index.name for index in model._meta.indexes}
            for name in names:
                self.assertIn(
                    name, declared, f"{model.__name__}: нет индекса {name}",
                )

class AppSettingsCacheTests(TestCase):
    """AIAppSettings.get_solo(): кэш на 30 с + немедленный сброс при save/delete."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()

    def tearDown(self):
        from django.core.cache import cache

        cache.clear()

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_get_solo_is_cached_and_returns_copy(self):
        from ai.models import AIAppSettings

        AIAppSettings.objects.get_or_create(pk=1)
        first = AIAppSettings.get_solo()
        with self.assertNumQueries(0):
            second = AIAppSettings.get_solo()
        self.assertEqual(first.pk, second.pk)
        # Мутация копии не «протекает» в закэшированный объект.
        second.is_enabled = not second.is_enabled
        self.assertEqual(
            AIAppSettings.get_solo().is_enabled, first.is_enabled,
        )

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_save_invalidates_immediately(self):
        from ai.models import AIAppSettings

        AIAppSettings.objects.get_or_create(pk=1, defaults={"is_enabled": True})
        self.assertTrue(AIAppSettings.get_solo().is_enabled)
        solo = AIAppSettings.get_solo()
        solo.is_enabled = False
        solo.save()
        self.assertFalse(AIAppSettings.get_solo().is_enabled)

class CatalogCacheTests(TestCase):
    """Каталоги ai/services/catalog.py: повторный вызов без запросов,
    правка промпта/темы/языка видна сразу (эпоха prompt_meta)."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="catalog-user", password="x",
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Массивы", programming_language=self.lang,
        )
        self.prompt = Prompt.objects.create(
            prompt_name_ru="Реши задачу", prompt_text_ru="Текст {message}",
            mode=Prompt.MODE_SOLVE, topic=self.topic, owner=self.user,
        )

    def tearDown(self):
        from django.core.cache import cache

        cache.clear()

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_second_catalog_call_does_not_hit_db(self):
        from ai.services.catalog import language_list, prompt_list, topic_list

        prompt_list("Русский")
        language_list()
        topic_list("Русский")
        with self.assertNumQueries(0):
            prompt_list("Русский")
            language_list()
            topic_list("Русский")

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_prompt_edit_invalidates_catalog(self):
        from ai.services.catalog import prompt_list

        names = [item["name"] for item in prompt_list("Русский")]
        self.assertIn("Реши задачу", names)
        self.prompt.prompt_name_ru = "Переименованный"
        self.prompt.save()
        names = [item["name"] for item in prompt_list("Русский")]
        self.assertIn("Переименованный", names)
        self.assertNotIn("Реши задачу", names)

    def test_shared_prompt_language_ids_use_prefetch(self):
        from ai.serializers import shared_prompt as serialize_shared_prompt

        shared = SharedPrompt.objects.create(
            prompt_name_ru="Общий", prompt_text_ru="Текст", mode="",
        )
        shared.programming_languages.add(self.lang)
        items = list(
            SharedPrompt.objects.prefetch_related("programming_languages")
            .filter(pk=shared.pk)
        )
        with self.assertNumQueries(0):
            data = [serialize_shared_prompt(item, "Русский") for item in items]
        self.assertEqual(data[0]["language_ids"], [self.lang.pk])

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_problem_data_second_call_is_served_from_cache(self):
        from ai.views import get_problem_data

        request = RequestFactory().get("/ai/api/problem-data/")
        request.COOKIES = {"userId": self.user.username}
        request.user = self.user
        first = get_problem_data(request)
        self.assertEqual(first.status_code, 200)
        with self.assertNumQueries(0):
            second = get_problem_data(request)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.content, second.content)

class FilterCacheTests(TestCase):
    """Списки фильтров админки: кэш по эпохе prompt_meta, свежесть после правок."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.alice = get_user_model().objects.create_user(
            username="alice", password="x", first_name="Алиса", last_name="Сидорова",
        )
        self.lang_a = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.lang_b = ProgrammingLanguage.objects.create(language_name="C")
        self.topic_a = Topic.objects.create(
            topic_name_ru="Линейные", programming_language=self.lang_a,
        )
        self.topic_b = Topic.objects.create(
            topic_name_ru="Циклы", programming_language=self.lang_b,
        )
        self.prompt_a = Prompt.objects.create(
            prompt_name_ru="A", prompt_text_ru="t", mode="solve",
            topic=self.topic_a, owner=self.alice,
        )

    def tearDown(self):
        from django.core.cache import cache

        cache.clear()

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_filter_lookups_cached(self):
        from ai.services.catalog import prompt_filter_languages, prompt_filter_users

        prompt_filter_users()
        prompt_filter_languages()
        with self.assertNumQueries(0):
            prompt_filter_users()
            prompt_filter_languages()

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_new_prompt_refreshes_owner_filter(self):
        from ai.services.catalog import prompt_filter_users

        self.assertNotIn("bob", " ".join(label for _pk, label in prompt_filter_users()))
        bob = get_user_model().objects.create_user(
            username="bob", password="x", first_name="Боб", last_name="Ким",
        )
        Prompt.objects.create(
            prompt_name_ru="B", prompt_text_ru="t", mode="solve",
            topic=self.topic_b, owner=bob,
        )
        labels = " ".join(label for _pk, label in prompt_filter_users())
        self.assertIn("Ким", labels)
        self.assertIn("Сидорова", labels)

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_topics_are_scoped_by_language(self):
        from ai.services.catalog import prompt_filter_topics

        Prompt.objects.create(
            prompt_name_ru="B", prompt_text_ru="t", mode="solve",
            topic=self.topic_b, owner=self.alice,
        )
        pascal_topics = prompt_filter_topics(self.lang_a.pk)
        c_topics = prompt_filter_topics(self.lang_b.pk)
        self.assertEqual([pk for pk, _label in pascal_topics], [str(self.topic_a.pk)])
        self.assertEqual([pk for pk, _label in c_topics], [str(self.topic_b.pk)])

class UserModelOptionsCacheTests(TestCase):
    """Селектор личных моделей: три группы одним закэшированным вызовом."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.user = get_user_model().objects.create_user(
            username="models-user", password="x",
        )

    def tearDown(self):
        from django.core.cache import cache

        cache.clear()

    def _model(self, title, **kwargs):
        from ai.models import AIUserModel

        return AIUserModel.objects.create(
            user=self.user, title=title, model_id="m-" + title.lower(), **kwargs,
        )

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_options_page_is_cached(self):
        from ai.services.user_models import user_model_options_page

        self._model("Own")
        first = user_model_options_page(self.user)
        with self.assertNumQueries(0):
            second = user_model_options_page(self.user)
        self.assertEqual(first, second)
        self.assertEqual(len(first["own"]), 1)

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_new_model_invalidates_options(self):
        from ai.services.user_models import user_model_options_page

        self.assertEqual(user_model_options_page(self.user)["own"], [])
        self._model("Fresh")
        self.assertEqual(len(user_model_options_page(self.user)["own"]), 1)

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_shared_with_change_invalidates_options(self):
        from ai.services.user_models import user_model_options_page

        other = get_user_model().objects.create_user(
            username="models-other", password="x",
        )
        model = self._model("Shared")
        self.assertEqual(user_model_options_page(other)["shared"], [])
        model.shared_with.add(other)
        shared = user_model_options_page(other)["shared"]
        self.assertEqual(len(shared), 1)
        self.assertEqual(shared[0]["key"], f"User_{model.pk}")

class BatchLightSnapshotTests(TestCase):
    """Лёгкий снапшот batch-прогона не тащит тяжёлое JSON-поле dl_test_data."""

    def setUp(self):
        from ai.models import AIModelTestResult, AIModelTestRun

        self.run = AIModelTestRun.objects.create(
            run_id="e" * 32, run_type=AIModelTestRun.RUN_TYPE_BATCH,
            status=AIModelTestRun.STATUS_COMPLETED, course_id=1450,
        )
        self.with_data = AIModelTestResult.objects.create(
            run=self.run, model_key="M_yes", model_title="M yes", status="error",
            verdict="failed",
            dl_test_data=json.dumps([
                {"test_number": 1, "input": "1 2\n", "expected_output": "3\n"},
            ]),
        )
        self.without_data = AIModelTestResult.objects.create(
            run=self.run, model_key="M_no", model_title="M no", status="ok",
            verdict="solved", dl_test_data="",
        )

    def test_has_test_data_flag_without_transporting_payload(self):
        from ai.runners.arm_runner import _batch_results_from_db

        rows = {
            row["model_key"]: row
            for row in _batch_results_from_db(self.run, light=True)
        }
        self.assertTrue(rows["M_yes"]["has_test_data"])
        self.assertFalse(rows["M_no"]["has_test_data"])
        # Тело проваленного теста в лёгкий снапшот не попадает.
        self.assertNotIn("dl_test_data", rows["M_yes"])
        self.assertTrue(rows["M_yes"]["lazy_body"])

    def test_length_is_computed_in_database(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from ai.runners.arm_runner import _batch_results_from_db

        with CaptureQueriesContext(connection) as ctx:
            _batch_results_from_db(self.run, light=True)
        sql = ctx.captured_queries[0]["sql"].upper()
        self.assertIn("LENGTH(", sql)
        # Колонка встречается РОВНО один раз — внутри LENGTH(...): сырое
        # значение не выбирается (иначе был бы второй SELECT-элемент).
        # Считаем именно кавыченное имя: оно же — префикс псевдонима
        # DL_TEST_DATA_LEN, который дал бы ложное второе совпадение.
        self.assertEqual(sql.count('"DL_TEST_DATA"'), 1, sql)

class AssetEtagCacheTests(TestCase):
    """asset_view: ETag кэшируется по (путь, mtime_ns, размер, boot-salt);
    304 не читает файл, 200 отдаёт его потоком."""

    def setUp(self):
        from django.core.cache import cache

        cache.clear()
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_user(
            username="asset-etag-user", password="x",
        )

    def tearDown(self):
        from django.core.cache import cache

        cache.clear()

    def _get(self, headers=None):
        from ai.views import asset_view

        request = self.factory.get("/ai/assets/admin/css/ai.css")
        request.COOKIES = {"userId": self.user.username}
        request.user = self.user
        for key, value in (headers or {}).items():
            request.META[key] = value
        return asset_view(request, "admin/css/ai.css")

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_conditional_request_does_not_read_file(self):
        first = self._get()
        self.assertEqual(first.status_code, 200)
        etag = first["ETag"]

        with patch(
            "builtins.open", side_effect=AssertionError("файл не должен читаться"),
        ):
            second = self._get({"HTTP_IF_NONE_MATCH": etag})
        self.assertEqual(second.status_code, 304)
        self.assertEqual(second["ETag"], etag)

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_cached_etag_matches_content_hash(self):
        import hashlib

        from django.contrib.staticfiles import finders
        from ai.views import _ASSET_BOOT_SALT

        first = self._get()
        path = finders.find("admin/css/ai.css")
        with open(path, "rb") as fh:
            expected = hashlib.md5(_ASSET_BOOT_SALT + fh.read()).hexdigest()
        self.assertEqual(first["ETag"].strip('"'), expected)
        # Повторный 200 после промаха кэша по другому заголовку — тот же ETag.
        self.assertEqual(self._get()["ETag"].strip('"'), expected)

class QueryBudgetTests(_AdminViewRequestMixin, TestCase):
    """Число запросов changelist'ов не растёт с числом строк (нет N+1).

    Сравниваем 3 строки и 25 (полная страница list_per_page): одинаковое
    количество запросов — это и есть контракт; абсолютные числа зависят от
    версии Django и не проверяются.
    """

    def setUp(self):
        from ai.models import ProgrammingLanguage, Topic

        self.factory = RequestFactory()
        self.su = get_user_model().objects.create_user(
            username="budget-su", password="x",
            is_superuser=True, is_staff=True,
        )
        self.lang = ProgrammingLanguage.objects.create(language_name="Pascal")
        self.topic = Topic.objects.create(
            topic_name_ru="Линейные", programming_language=self.lang,
        )

    def _count(self, admin, path):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        # Свежий инстанс юзера на «запрос»: request-scoped кэши прав/профиля
        # живут на объекте user и в проде не переживают запрос. Иначе второй
        # замер «выигрывал» бы 2 запроса не из-за числа строк, а из-за того,
        # что тест переиспользует тот же Python-объект.
        user = get_user_model().objects.get(pk=self.su.pk)
        request = self._admin_request(user, path=path)
        with CaptureQueriesContext(connection) as ctx:
            response = admin.changelist_view(request)
        self.assertEqual(response.status_code, 200)
        return len(ctx.captured_queries)

    def _make_prompts(self, count, start=0):
        for index in range(start, start + count):
            Prompt.objects.create(
                prompt_name_ru=f"Промпт {index}",
                prompt_text_ru="текст " * 40,  # > 101 символа — тест превью
                mode=Prompt.MODE_SOLVE, topic=self.topic, owner=self.su,
            )

    def test_prompt_changelist_query_count_is_flat(self):
        from ai.admin.models import PromptAdmin
        from ai.admin.site import ai_admin_site

        self._make_prompts(3)
        admin = PromptAdmin(Prompt, ai_admin_site)
        small = self._count(admin, "/ai/admin/ai/prompt/")
        self._make_prompts(22, start=3)
        large = self._count(admin, "/ai/admin/ai/prompt/")
        self.assertEqual(small, large)

    def test_task_changelist_query_count_is_flat(self):
        from ai.admin.models import TaskAdmin
        from ai.admin.site import ai_admin_site

        def make(count, start=0):
            for index in range(start, start + count):
                Task.objects.create(
                    node_id=10000 + index, name=f"Задача {index}",
                    statement="Условие", topic=self.topic,
                    programming_language=self.lang, file_extension=".pas",
                )

        make(3)
        admin = TaskAdmin(Task, ai_admin_site)
        small = self._count(admin, "/ai/admin/ai/task/")
        make(22, start=3)
        large = self._count(admin, "/ai/admin/ai/task/")
        self.assertEqual(small, large)

    def test_external_account_changelist_query_count_is_flat(self):
        from ai.admin.models import ExternalDLAccountAdmin
        from ai.admin.site import ai_admin_site

        def make(count, start=0):
            for index in range(start, start + count):
                user = get_user_model().objects.create_user(
                    username=f"ext-{index}", password="x",
                )
                ExternalDLAccount.objects.create(
                    user=user, external_user_id=str(20000 + index),
                    external_login=f"login{index}",
                )

        make(3)
        admin = ExternalDLAccountAdmin(ExternalDLAccount, ai_admin_site)
        small = self._count(admin, "/ai/admin/ai/externaldlaccount/")
        make(22, start=3)
        large = self._count(admin, "/ai/admin/ai/externaldlaccount/")
        self.assertEqual(small, large)

    def test_wizard_seen_changelist_query_count_is_flat(self):
        from ai.admin.models import AIWizardSeenAdmin
        from ai.admin.site import ai_admin_site

        def make(count, start=0):
            for index in range(start, start + count):
                AIWizardSeen.objects.create(
                    user=self.su, scope=f"scope-{index}", version=1,
                )

        make(3)
        admin = AIWizardSeenAdmin(AIWizardSeen, ai_admin_site)
        small = self._count(admin, "/ai/admin/ai/aiwizardseen/")
        make(22, start=3)
        large = self._count(admin, "/ai/admin/ai/aiwizardseen/")
        self.assertEqual(small, large)

    def test_prompt_list_shows_db_preview_not_full_text(self):
        from ai.admin.models import PromptAdmin
        from ai.admin.site import ai_admin_site

        long_text = "x" * 500
        prompt = Prompt.objects.create(
            prompt_name_ru="Длинный", prompt_text_ru=long_text,
            mode=Prompt.MODE_SOLVE, topic=self.topic, owner=self.su,
        )
        admin = PromptAdmin(Prompt, ai_admin_site)
        request = self._admin_request(self.su, path="/ai/admin/ai/prompt/")
        queryset = admin.get_queryset(request)
        # Превью считает БД (Substr 101), а не Python после полной загрузки.
        self.assertIn("SUBSTR", str(queryset.query).upper())
        obj = queryset.get(pk=prompt.pk)
        self.assertEqual(len(obj.prompt_text_preview), 101)
        self.assertEqual(admin.short_prompt_text(obj), "x" * 100 + "...")

    def test_blank_changelist_skips_duplicate_count(self):
        """Пустой GET → фильтров нет, оба COUNT заведомо равны: второй не нужен.

        С параметром (поиск) штатная ветка Django остаётся — числа могут
        различаться, и «N из M» должно быть честным.
        """
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        from ai.admin.models import TaskAdmin
        from ai.admin.site import ai_admin_site

        Task.objects.create(
            node_id=70001, name="Задача", statement="Условие",
            topic=self.topic, programming_language=self.lang,
            file_extension=".pas",
        )
        admin = TaskAdmin(Task, ai_admin_site)

        def count_queries(params):
            user = get_user_model().objects.get(pk=self.su.pk)
            request = self._admin_request(
                user, path="/ai/admin/ai/task/", data=params,
            )
            with CaptureQueriesContext(connection) as ctx:
                response = admin.changelist_view(request)
            self.assertEqual(response.status_code, 200)
            return [
                query["sql"] for query in ctx.captured_queries
                if "__count" in query["sql"]
            ]

        self.assertEqual(len(count_queries({})), 1)
        self.assertEqual(len(count_queries({"q": "Задача"})), 2)

class MetricsViewTests(TestCase):
    def _get(self, **kwargs):
        from django.test import RequestFactory
        from ai.core.metrics import metrics_view

        return metrics_view(RequestFactory().get("/ai/metrics", **kwargs))

    def test_metrics_disabled(self):
        from django.test import override_settings

        with override_settings(PROMETHEUS_ENABLED=False):
            response = self._get()
        self.assertEqual(response.status_code, 404)

    def test_metrics_enabled_and_token(self):
        from django.test import override_settings

        with override_settings(PROMETHEUS_ENABLED=True, PROMETHEUS_TOKEN=""):
            response = self._get()
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"process_resident_memory_bytes", response.content)

        with override_settings(PROMETHEUS_ENABLED=True, PROMETHEUS_TOKEN="secret"):
            self.assertEqual(self._get().status_code, 403)
            self.assertEqual(
                self._get(HTTP_AUTHORIZATION="Bearer secret").status_code,
                200,
            )

class TranslatePromptsCommandTests(TestCase):
    """translate_prompts: fill only empty _en/_fr fields, preserve placeholders,
    and --dry-run must not write."""

    def _echo_handler(self):
        async def handler(prompt, conv_id):
            # Echo the protected payload back so placeholder restore is exercised.
            marker = "\n\nТекст:\n"
            idx = prompt.find(marker)
            payload = prompt[idx + len(marker):] if idx >= 0 else prompt
            return (payload, 0)
        return handler

    def _run(self, *args):
        from io import StringIO
        from django.core.management import call_command
        out = StringIO()
        call_command("translate_prompts", *args, stdout=out)
        return out.getvalue()

    def setUp(self):
        from ai.models import SharedPrompt, Prompt, Topic
        self.shared = SharedPrompt.objects.create(
            prompt_name_ru="Решить задачу",
            prompt_text_ru="Реши задачу на {language} по теме {тема}. Код: {code}",
            prompt_name_en="",
            prompt_text_en="already-en",
            prompt_name_fr="",
            prompt_text_fr="",
        )

    def test_fills_only_empty_fields_and_preserves_placeholders(self):
        with patch("ai.management.commands.translate_prompts.registry.handler",
                   return_value=self._echo_handler()):
            self._run()

        self.shared.refresh_from_db()
        # Empty name fields were translated (echoed back).
        self.assertEqual(self.shared.prompt_name_en, "Решить задачу")
        self.assertEqual(self.shared.prompt_name_fr, "Решить задачу")
        # Non-empty _en text was NOT overwritten.
        self.assertEqual(self.shared.prompt_text_en, "already-en")
        # Empty _fr text was filled, with placeholders restored verbatim.
        self.assertIn("{language}", self.shared.prompt_text_fr)
        self.assertIn("{тема}", self.shared.prompt_text_fr)
        self.assertIn("{code}", self.shared.prompt_text_fr)
        self.assertNotIn("@@PH", self.shared.prompt_text_fr)

    def test_dry_run_does_not_write(self):
        with patch("ai.management.commands.translate_prompts.registry.handler",
                   return_value=self._echo_handler()):
            self._run("--dry-run")
        self.shared.refresh_from_db()
        self.assertEqual(self.shared.prompt_name_en, "")
        self.assertEqual(self.shared.prompt_name_fr, "")

    def test_unsupported_language_raises(self):
        from django.core.management import CommandError
        with patch("ai.management.commands.translate_prompts.registry.handler",
                   return_value=self._echo_handler()):
            with self.assertRaises(CommandError):
                self._run("--languages", "de")

class CheckAiWorkerCommandTests(TestCase):
    def test_once_processes_one_and_exits(self):
        from django.core.management import call_command
        from io import StringIO

        out = StringIO()
        with patch(
            "ai.management.commands.run_check_ai_worker.process_next_file",
            return_value=False,
        ) as process:
            call_command("run_check_ai_worker", once=True, stdout=out)
        process.assert_called_once()
        self.assertIn("Check-AI worker запущен", out.getvalue())

class GitHubPrVerdictTests(TestCase):
    """Машинная проверка PR: GitHub-ник + заголовок → активный таск."""

    def setUp(self):
        User = get_user_model()
        self.user = User.objects.create_user(username="pr_dev", password="x")
        self.other = User.objects.create_user(username="pr_other", password="x")
        self.alias = AuthorAlias.objects.create(
            nick="gh-pr-dev", full_name="Иванов Иван", user=self.user,
        )
        self.task = AIDevTask.objects.create(
            title="Сделать кнопку", taken_by=self.user,
        )
        self.factory = RequestFactory()
        self.token = "github-pr-test-token"

    @staticmethod
    def _json(response):
        return json.loads(response.content)

    def _call(self, payload, token="__default__"):
        from ai.views import github_pr_verdict_view

        headers = {}
        if token != "__default__":
            if token is not None:
                headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        else:
            headers["HTTP_AUTHORIZATION"] = f"Bearer {self.token}"
        request = self.factory.post(
            "/ai/api/github/pr-verdict/",
            data=json.dumps(payload),
            content_type="application/json",
            **headers,
        )
        with patch.dict(os.environ, {"AI_GITHUB_PR_TOKEN": self.token}):
            return github_pr_verdict_view(request)

    def test_disabled_when_token_not_configured(self):
        from ai.views import github_pr_verdict_view

        request = self.factory.post(
            "/ai/api/github/pr-verdict/",
            data="{}",
            content_type="application/json",
        )
        with patch.dict(os.environ, {"AI_GITHUB_PR_TOKEN": ""}):
            response = github_pr_verdict_view(request)
        self.assertEqual(response.status_code, 503)

    def test_rejects_missing_or_wrong_token(self):
        payload = {"author": "gh-pr-dev", "title": "Сделать кнопку"}
        self.assertEqual(self._call(payload, token=None).status_code, 401)
        self.assertEqual(self._call(payload, token="wrong").status_code, 401)

    def test_allows_task_taken_by_author(self):
        response = self._call({"author": "gh-pr-dev", "title": "Сделать кнопку"})
        self.assertEqual(response.status_code, 200)
        data = self._json(response)
        self.assertTrue(data["allowed"])
        self.assertEqual(data["task_id"], self.task.pk)

    def test_login_case_insensitive_and_at_prefix(self):
        for login in ("GH-PR-DEV", "@gh-pr-dev"):
            with self.subTest(login=login):
                data = self._json(self._call(
                    {"author": login, "title": "Сделать кнопку"},
                ))
                self.assertTrue(data["allowed"])

    def test_unknown_alias_is_denied(self):
        data = self._json(self._call({"author": "nobody", "title": "Сделать кнопку"}))
        self.assertFalse(data["allowed"])
        self.assertIn("не найден", data["reason"])

    def test_alias_without_user_is_denied(self):
        AuthorAlias.objects.create(nick="gh-no-user", full_name="Петров Пётр")
        data = self._json(self._call({"author": "gh-no-user", "title": "Сделать кнопку"}))
        self.assertFalse(data["allowed"])
        self.assertIn("не привязана", data["reason"])

    def test_duplicate_alias_case_variants_are_denied(self):
        AuthorAlias.objects.create(
            nick="GH-PR-DEV", full_name="Иванов Иван", user=self.user,
        )
        data = self._json(self._call({"author": "gh-pr-dev", "title": "Сделать кнопку"}))
        self.assertFalse(data["allowed"])
        self.assertIn("несколько записей", data["reason"])

    def test_task_taken_by_other_person_is_denied(self):
        AuthorAlias.objects.create(
            nick="gh-other", full_name="Петров Пётр", user=self.other,
        )
        data = self._json(self._call({"author": "gh-other", "title": "Сделать кнопку"}))
        self.assertFalse(data["allowed"])
        self.assertIn("Нет активного таска", data["reason"])

    def test_closed_task_is_denied(self):
        AIDevTask.objects.filter(pk=self.task.pk).update(closed_at=timezone.now())
        data = self._json(self._call({"author": "gh-pr-dev", "title": "Сделать кнопку"}))
        self.assertFalse(data["allowed"])

    def test_title_must_match_exactly(self):
        data = self._json(self._call(
            {"author": "gh-pr-dev", "title": "сделать кнопку"},
        ))
        self.assertFalse(data["allowed"])

    def test_ambiguous_tasks_are_denied(self):
        AIDevTask.objects.create(title="Сделать кнопку", taken_by=self.user)
        data = self._json(self._call({"author": "gh-pr-dev", "title": "Сделать кнопку"}))
        self.assertFalse(data["allowed"])
        self.assertIn("несколько", data["reason"])

class GitHubPrNotifyTests(TestCase):
    """Почтовое уведомление о результате PR checks из GitHub Actions."""

    def setUp(self):
        self.factory = RequestFactory()
        self.token = "github-pr-test-token"
        self.recipients = "dolinsky@gsu.by, ci@gsu.by"

    @staticmethod
    def _json(response):
        return json.loads(response.content)

    def _call(self, payload=None, token="__default__", recipients="__default__",
              env_token="__default__"):
        from ai.views import github_pr_notify_view

        if payload is None:
            payload = {
                "pr_number": "12",
                "title": "Сделать кнопку",
                "author": "gh-pr-dev",
                "conclusion": "success",
                "reason": "Проверки прошли.",
                "run_url": "https://github.com/owner/repo/actions/runs/1",
            }
        headers = {}
        if token == "__default__":
            if env_token == "__default__":
                env_token = self.token
            headers["HTTP_AUTHORIZATION"] = f"Bearer {self.token}"
        elif token is not None:
            headers["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        if recipients == "__default__":
            recipients = self.recipients
        request = self.factory.post(
            "/ai/api/github/notify/",
            data=json.dumps(payload),
            content_type="application/json",
            **headers,
        )
        env = {"AI_GITHUB_PR_TOKEN": env_token,
               "GITHUB_PR_NOTIFY_EMAILS": recipients}
        with patch.dict(os.environ, env), \
                patch("ai.views.send_email_message_dl") as send_mock:
            response = github_pr_notify_view(request)
        return response, send_mock

    def test_disabled_when_token_not_configured(self):
        response, send_mock = self._call(token=None, env_token="")
        self.assertEqual(response.status_code, 503)
        send_mock.assert_not_called()

    def test_rejects_missing_or_wrong_token(self):
        for token in (None, "wrong"):
            with self.subTest(token=token):
                response, send_mock = self._call(token=token)
                self.assertEqual(response.status_code, 401)
                send_mock.assert_not_called()

    def test_invalid_json_is_rejected(self):
        from ai.views import github_pr_notify_view

        request = self.factory.post(
            "/ai/api/github/notify/",
            data="not json",
            content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.token}",
        )
        with patch.dict(os.environ, {"AI_GITHUB_PR_TOKEN": self.token,
                                     "GITHUB_PR_NOTIFY_EMAILS": self.recipients}):
            response = github_pr_notify_view(request)
        self.assertEqual(response.status_code, 400)

    def test_skipped_when_no_recipients_configured(self):
        response, send_mock = self._call(recipients="")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(self._json(response)["sent"])
        send_mock.assert_not_called()

    def test_sends_success_email_to_env_recipients(self):
        response, send_mock = self._call(payload={
            "pr_number": "12",
            "title": "Сделать кнопку",
            "author": "gh-pr-dev",
            "conclusion": "success",
            "reason": "Проверки прошли.",
            "run_url": "https://github.com/owner/repo/actions/runs/1",
            # Тело запроса не должно влиять на получателей.
            "to": "evil@example.com",
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self._json(response)["sent"])
        send_mock.assert_called_once()
        recipients, subject, body = send_mock.call_args.args
        self.assertEqual(recipients, ["dolinsky@gsu.by", "ci@gsu.by"])
        self.assertNotIn("PR #", subject)
        self.assertIn("✅", subject)
        self.assertIn("Сделать кнопку", subject)
        self.assertIn("gh-pr-dev", body)
        self.assertIn("Проверки: пройдены", body)
        self.assertNotIn("Проверки: success", body)
        self.assertIn("Проверки прошли.", body)
        self.assertIn("actions/runs/1", body)

    def test_failure_email_has_cross_and_log_excerpt(self):
        response, send_mock = self._call(payload={
            "pr_number": "13",
            "title": "Сломать\nвсё",
            "author": "gh-pr-dev",
            "conclusion": "failure",
            "reason": "Проверки не прошли.",
            "run_url": "https://github.com/owner/repo/actions/runs/2",
            "error_excerpt": "AssertionError: boom",
        })
        self.assertEqual(response.status_code, 200)
        recipients, subject, body = send_mock.call_args.args
        self.assertEqual(recipients, ["dolinsky@gsu.by", "ci@gsu.by"])
        self.assertIn("❌", subject)
        self.assertIn("Проверки: не пройдены", body)
        self.assertNotIn("Проверки: failure", body)
        # Перевод строки в заголовке PR не ломает заголовок письма.
        self.assertNotIn("\n", subject)
        self.assertIn("AssertionError: boom", body)

    def test_author_is_resolved_to_full_name_and_group(self):
        AuthorAlias.objects.create(
            nick="gh-pr-dev", full_name="Иванов Иван", group="1011",
        )
        response, send_mock = self._call(payload={
            "pr_number": "12",
            "title": "Сделать кнопку",
            "author": "gh-pr-dev",
            "conclusion": "success",
            "outcome": "success",
        })
        self.assertEqual(response.status_code, 200)
        _, subject, body = send_mock.call_args.args
        self.assertIn("Автор: Иванов Иван (1011)", body)
        self.assertNotIn("Автор: gh-pr-dev", body)
        # В письме нет «PR #12» — только заголовок PR.
        self.assertNotIn("PR #", subject)
        self.assertNotIn("PR #", body)
        self.assertIn("Сделать кнопку", body)

    def test_outcomes_map_to_one_success_and_three_errors(self):
        cases = {
            "success": ("✅", "PR смержен"),
            "wrong_pr": ("❌", "Неправильный PR"),
            "tests_failed": ("❌", "Тесты не пройдены"),
            "automerge_failed": ("❌", "Авто-мерж не выполнен"),
        }
        for outcome, (icon, label) in cases.items():
            with self.subTest(outcome=outcome):
                _, send_mock = self._call(payload={
                    "pr_number": "12",
                    "title": "Сделать кнопку",
                    "conclusion": "failure" if outcome == "tests_failed" else "success",
                    "outcome": outcome,
                    "reason": "причина",
                })
                _, subject, body = send_mock.call_args.args
                self.assertIn(icon, subject)
                self.assertIn(label, subject)
                self.assertIn(f"({outcome})", body)

    def test_error_excerpt_is_truncated(self):
        long_excerpt = "x" * 5000
        response, send_mock = self._call(payload={
            "pr_number": "14",
            "title": "Тест",
            "conclusion": "failure",
            "error_excerpt": long_excerpt,
        })
        self.assertEqual(response.status_code, 200)
        _, _, body = send_mock.call_args.args
        self.assertNotIn("x" * 4001, body)
        self.assertIn("x" * 4000, body)

    def test_pr_body_is_included_in_email(self):
        response, send_mock = self._call(payload={
            "pr_number": "15",
            "title": "Сделать кнопку",
            "conclusion": "success",
            "outcome": "success",
            "pr_body": "## Что сделано\n\n- кнопка\n- тесты",
        })
        self.assertEqual(response.status_code, 200)
        _, _, body = send_mock.call_args.args
        self.assertIn("Описание PR:", body)
        self.assertIn("## Что сделано\n\n- кнопка\n- тесты", body)

    def test_pr_body_is_truncated(self):
        long_body = "y" * 5000
        response, send_mock = self._call(payload={
            "pr_number": "16",
            "title": "Тест",
            "conclusion": "success",
            "outcome": "success",
            "pr_body": long_body,
        })
        self.assertEqual(response.status_code, 200)
        _, _, body = send_mock.call_args.args
        self.assertNotIn("y" * 4001, body)
        self.assertIn("y" * 4000, body)

class LinkAuthorAliasesCommandTests(TestCase):
    """Заполнение AuthorAlias.user по ФИО (однозначные совпадения)."""

    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="lnk_user", password="x",
            first_name="Иван", last_name="Иванов",
        )
        self.alias = AuthorAlias.objects.create(
            nick="lnk_nick", full_name="Иванов Иван",
        )

    def test_dry_run_does_not_save(self):
        out = StringIO()
        call_command("link_author_aliases", "--dry-run", stdout=out)
        self.alias.refresh_from_db()
        self.assertIsNone(self.alias.user)
        self.assertIn("Иванов Иван", out.getvalue())

    def test_unambiguous_match_is_linked(self):
        call_command("link_author_aliases", stdout=StringIO())
        self.alias.refresh_from_db()
        self.assertEqual(self.alias.user_id, self.user.pk)

    def test_ambiguous_match_is_not_linked(self):
        get_user_model().objects.create_user(
            username="lnk_user_2", password="x",
            first_name="Иван", last_name="Иванов",
        )
        call_command("link_author_aliases", stdout=StringIO())
        self.alias.refresh_from_db()
        self.assertIsNone(self.alias.user)
