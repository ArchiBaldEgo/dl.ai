# Дополнительные тесты непокрытых ветвей ai/management/commands/sync_update_log.py.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

import datetime
import io
import os
import subprocess
from types import SimpleNamespace
from unittest.mock import patch

import requests
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from ai.management.commands import sync_update_log as sul
from ai.models import AuthorNickCanonical, UpdateLog


class SyncUpdateLogHelpersExtraTests(SimpleTestCase):
    def test_translate_commit_message_all_prefixes_and_unknown(self):
        self.assertEqual(sul._translate_commit_message("FEAT: new thing"),
                         "Нововведение: new thing")
        for prefix, russian in sul._PREFIX_MAP.items():
            self.assertEqual(sul._translate_commit_message(f"{prefix} text"),
                             f"{russian}: text")
        self.assertEqual(sul._translate_commit_message("просто сообщение"),
                         "просто сообщение")
        self.assertEqual(sul._translate_commit_message("fix:   "),
                         "Исправление: ")

    def test_parse_selection_edges(self):
        self.assertEqual(sul._parse_selection(None, 5), set())
        self.assertEqual(sul._parse_selection("  ", 5), set())
        for answer in ("a", "A", "все", " ВСЕ "):
            self.assertEqual(sul._parse_selection(answer, 3), {1, 2, 3})
        self.assertEqual(sul._parse_selection("1, 3-5", 5), {1, 3, 4, 5})
        self.assertEqual(sul._parse_selection("3-3", 5), {3})
        self.assertEqual(sul._parse_selection("1,,2", 5), {1, 2})
        for bad in ("-", "1-", "1-2-3", "0-2", "4-2", "1,0", "1,abc", "6", "-1"):
            self.assertIsNone(sul._parse_selection(bad, 5), bad)

    def test_github_repo_slug_variants_and_failures(self):
        def fake_run(stdout="https://github.com/owner/repo.git", returncode=0):
            return SimpleNamespace(returncode=returncode, stdout=stdout)

        with patch.object(sul.subprocess, "run", return_value=fake_run()) as run:
            self.assertEqual(sul._github_repo_slug(), "owner/repo")
        self.assertEqual(run.call_args.kwargs["timeout"], 10)
        for url in (
            "git@github.com:owner/repo.git",
            "https://github.com/owner/repo/",
            "git@github.com:owner/repo/",
        ):
            with patch.object(sul.subprocess, "run",
                              return_value=fake_run(stdout=url)):
                self.assertEqual(sul._github_repo_slug(), "owner/repo", url)
        for stdout in ("https://gitlab.com/owner/repo.git", "", None):
            with patch.object(sul.subprocess, "run",
                              return_value=fake_run(stdout=stdout)):
                self.assertEqual(sul._github_repo_slug(), "")
        with patch.object(sul.subprocess, "run",
                          return_value=fake_run(returncode=1)):
            self.assertEqual(sul._github_repo_slug(), "")
        with patch.object(sul.subprocess, "run", side_effect=OSError("no git")):
            self.assertEqual(sul._github_repo_slug(), "")
        with patch.object(sul.subprocess, "run",
                          side_effect=subprocess.SubprocessError("bad")):
            self.assertEqual(sul._github_repo_slug(), "")

    def test_resolve_full_hash_variants(self):
        with patch.object(sul.subprocess, "run", return_value=SimpleNamespace(
            returncode=0, stdout="abcdef123456\n",
        )) as run:
            self.assertEqual(sul._resolve_full_hash("abc"), "abcdef123456")
        self.assertEqual(run.call_args.args[0][-1], "abc^{commit}")
        with patch.object(sul.subprocess, "run", return_value=SimpleNamespace(
            returncode=1, stdout="deadbeef",
        )):
            self.assertEqual(sul._resolve_full_hash("abc"), "")
        with patch.object(sul.subprocess, "run", return_value=SimpleNamespace(
            returncode=0, stdout=None,
        )):
            self.assertEqual(sul._resolve_full_hash("abc"), "")
        with patch.object(sul.subprocess, "run", side_effect=OSError("no git")):
            self.assertEqual(sul._resolve_full_hash("abc"), "")
        with patch.object(sul.subprocess, "run",
                          side_effect=subprocess.SubprocessError("bad")):
            self.assertEqual(sul._resolve_full_hash("abc"), "")

    def test_fetch_pr_details_variants(self):
        class _Resp:
            def __init__(self, status_code=200, payload=None, json_exc=None):
                self.status_code = status_code
                self.ok = 200 <= status_code < 300
                self._payload = payload
                self._json_exc = json_exc

            def json(self):
                if self._json_exc is not None:
                    raise self._json_exc
                return self._payload

        with patch.object(sul.requests, "get") as get:
            self.assertEqual(sul._fetch_pr_details("abc", ""), "")
            self.assertEqual(sul._fetch_pr_details("", "owner/repo"), "")
        get.assert_not_called()

        with patch.dict(os.environ, {"GITHUB_API_TOKEN": " tok "}), \
                patch.object(sul.requests, "get",
                             return_value=_Resp(payload=[{"body": "  "}])) as get:
            self.assertEqual(sul._fetch_pr_details("abc", "owner/repo"), "")
        url = "https://api.github.com/repos/owner/repo/commits/abc/pulls"
        self.assertEqual(get.call_args.args[0], url)
        self.assertEqual(get.call_args.kwargs["headers"]["Authorization"],
                         "Bearer tok")
        self.assertEqual(get.call_args.kwargs["timeout"], 5)

        with patch.dict(os.environ, {"GITHUB_API_TOKEN": ""}), \
                patch.object(sul.requests, "get",
                             return_value=_Resp(payload=[
                                 {"body": None},
                                 {"body": "  First PR  "},
                                 {"body": "Second PR"},
                             ])) as get:
            self.assertEqual(sul._fetch_pr_details("abc", "owner/repo"),
                             "First PR")
        self.assertNotIn("Authorization", get.call_args.kwargs["headers"])

        with patch.object(sul.requests, "get",
                          side_effect=requests.RequestException("down")):
            self.assertIsNone(sul._fetch_pr_details("abc", "owner/repo"))
        for status in (403, 429, 500):
            with patch.object(sul.requests, "get",
                              return_value=_Resp(status_code=status)):
                self.assertIsNone(sul._fetch_pr_details("abc", "owner/repo"), status)
        with patch.object(sul.requests, "get", return_value=_Resp(status_code=404)):
            self.assertEqual(sul._fetch_pr_details("abc", "owner/repo"), "")
        with patch.object(sul.requests, "get",
                          return_value=_Resp(json_exc=ValueError("bad json"))):
            self.assertIsNone(sul._fetch_pr_details("abc", "owner/repo"))
        with patch.object(sul.requests, "get",
                          return_value=_Resp(payload={"not": "list"})):
            self.assertIsNone(sul._fetch_pr_details("abc", "owner/repo"))


class SyncUpdateLogCommandExtraTests(TestCase):
    def setUp(self):
        UpdateLog.objects.all().delete()
        AuthorNickCanonical.objects.all().delete()

    def _commit(self, short, date="2024-01-02", author="Alice",
                message="feat: thing", body="", full=None):
        return (short, full or f"full-{short}", date, author, message, body)

    def test_git_log_parsing_and_called_process_error(self):
        sep = sul._FIELD_SEP
        rec = sul._RECORD_SEP
        stdout = (
            f"abc{sep}fullabc{sep} 2024-01-02 {sep} Alice {sep}feat: X{sep} body \n"
            f"{rec}broken-record{rec}"
            f"\r\n{rec}"
            f"def{sep}fulldef{sep}2024-01-03{sep}Bob{sep}fix: Y{sep}{rec}"
        )
        with patch.object(sul.subprocess, "run", return_value=SimpleNamespace(
            stdout=stdout,
        )) as run:
            commits = sul._git_log()
        self.assertEqual(commits, [
            ("abc", "fullabc", "2024-01-02", "Alice", "feat: X", "body"),
            ("def", "fulldef", "2024-01-03", "Bob", "fix: Y", ""),
        ])
        self.assertEqual(run.call_args.kwargs["env"]["TZ"], "Europe/Moscow")
        self.assertIn("--no-merges", run.call_args.args[0])
        self.assertTrue(run.call_args.kwargs["check"])

        err = io.StringIO()
        exc = subprocess.CalledProcessError(128, ["git"], stderr="fatal: bad\n")
        with patch.object(sul.subprocess, "run", side_effect=exc), \
                patch.object(sul.sys, "stderr", err):
            with self.assertRaises(subprocess.CalledProcessError):
                sul._git_log()
        self.assertEqual(err.getvalue(), "fatal: bad\n")

    def test_new_commits_filters_existing_hashes(self):
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="old",
            author="A", commit_hash="abc",
        )
        commits = [
            self._commit("abc", message="old"),
            self._commit("def", message="new"),
        ]
        self.assertEqual(sul._new_commits(commits), [commits[1]])

    def test_create_rows_selected_hidden_and_invalid_date(self):
        commits = [
            self._commit("bad", date="not-a-date", message="feat: X"),
            self._commit("ok", date="2024-02-03", author="nick",
                         message="FEAT: thing", body="  body text  "),
        ]
        with patch.object(sul, "canonical_author",
                          return_value="Canon") as canon:
            added, hidden = sul._create_rows(commits, {2}, fetch_details=False)
        self.assertEqual((added, hidden), (1, 0))
        row = UpdateLog.objects.get(commit_hash="ok")
        self.assertFalse(row.hidden)
        self.assertEqual(row.description, "Нововведение: thing")
        self.assertEqual(row.details, "body text")
        self.assertEqual(row.author, "Canon")
        self.assertEqual(row.commit_date, datetime.date(2024, 2, 3))
        canon.assert_called_once_with("nick")
        self.assertFalse(UpdateLog.objects.filter(commit_hash="bad").exists())

        added, hidden = sul._create_rows(
            [self._commit("h1"), self._commit("h2")], None, fetch_details=False,
        )
        self.assertEqual((added, hidden), (0, 2))
        self.assertTrue(UpdateLog.objects.get(commit_hash="h1").hidden)
        self.assertTrue(UpdateLog.objects.get(commit_hash="h2").hidden)

    def test_create_rows_fetch_details_disabled_without_repo(self):
        commits = [self._commit("a1"), self._commit("a2")]
        with patch.object(sul, "_github_repo_slug", return_value="") as slug, \
                patch.object(sul, "_fetch_pr_details") as fetch:
            added, hidden = sul._create_rows(commits, {1, 2})
        self.assertEqual((added, hidden), (2, 0))
        slug.assert_called_once()
        fetch.assert_not_called()
        for row in UpdateLog.objects.all():
            self.assertEqual(row.details, "")

    def test_create_rows_fetch_details_none_disables_remaining_and_body(self):
        commits = [
            self._commit("f1"),
            self._commit("f2"),
            self._commit("f3", body="already set"),
            self._commit("f4"),
        ]
        err = io.StringIO()
        with patch.object(sul, "_github_repo_slug", return_value="owner/repo"), \
                patch.object(sul, "_fetch_pr_details",
                             side_effect=[None, "should-not-be-used"]) as fetch, \
                patch.object(sul.sys, "stderr", err):
            sul._create_rows(commits, {1, 2, 3, 4})
        self.assertEqual(fetch.call_count, 1)
        self.assertIn("GitHub API недоступен", err.getvalue())
        self.assertEqual(UpdateLog.objects.get(commit_hash="f1").details, "")
        self.assertEqual(UpdateLog.objects.get(commit_hash="f2").details, "")
        self.assertEqual(UpdateLog.objects.get(commit_hash="f3").details,
                         "already set")
        self.assertEqual(UpdateLog.objects.get(commit_hash="f4").details, "")

        UpdateLog.objects.all().delete()
        with patch.object(sul, "_github_repo_slug", return_value="owner/repo"), \
                patch.object(sul, "_fetch_pr_details",
                             side_effect=["PR body", "", ""]) as fetch:
            sul._create_rows(
                [self._commit("g1"), self._commit("g2"), self._commit("g3")],
                {1, 2, 3},
            )
        self.assertEqual(fetch.call_count, 3)
        self.assertEqual(UpdateLog.objects.get(commit_hash="g1").details, "PR body")
        self.assertEqual(UpdateLog.objects.get(commit_hash="g2").details, "")
        self.assertEqual(UpdateLog.objects.get(commit_hash="g3").details, "")

    def test_handle_no_new_commits_and_rebuild(self):
        out = io.StringIO()
        with patch.object(sul, "_git_log", return_value=[]):
            call_command("sync_update_log", stdout=out)
        self.assertIn("Новых коммитов нет (всего в git: 0)", out.getvalue())

        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="old",
            author="A", commit_hash="old",
        )
        commits = [self._commit("new")]
        out = io.StringIO()
        with patch.object(sul, "_git_log", return_value=commits), \
                patch.object(sul, "_create_rows", return_value=(1, 0)) as create:
            call_command("sync_update_log", rebuild=True, stdout=out)
        self.assertIn("Удалено 1 старых записей", out.getvalue())
        self.assertIn("Синхронизировано 1 новых коммитов", out.getvalue())
        create.assert_called_once_with(commits, {1})
        self.assertFalse(UpdateLog.objects.filter(commit_hash="old").exists())

    def test_handle_dispatches_fix_authors_and_backfill_details(self):
        out = io.StringIO()
        with patch.object(sul.Command, "_fix_authors") as fix:
            call_command("sync_update_log", fix_authors=True, stdout=out)
        fix.assert_called_once()
        with patch.object(sul.Command, "_backfill_details") as backfill:
            call_command("sync_update_log", backfill_details=True, stdout=out)
        backfill.assert_called_once()

    def test_fix_authors_explicit_canonical_and_case_merge(self):
        AuthorNickCanonical.objects.create(nick="Canon")
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="1",
            author="canon", commit_hash="h1",
        )
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="2",
            author="Canon", commit_hash="h2",
        )
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="3",
            author="kuzyatmd", commit_hash="h3",
        )
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="4",
            author="KuzyaTMD", commit_hash="h4",
        )
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="5",
            author="Solo", commit_hash="h5",
        )
        out = io.StringIO()
        with patch.object(sul, "canonical_author",
                          side_effect=lambda nick: (
                              "KuzyaTMD" if nick == "KuzyaTMD" else nick
                          )) as canon, \
                patch.object(sul, "invalidate_canonical_author_cache") as invalidate:
            sul.Command(stdout=out).handle(fix_authors=True)
        self.assertEqual(UpdateLog.objects.get(commit_hash="h1").author, "Canon")
        self.assertEqual(UpdateLog.objects.get(commit_hash="h3").author, "KuzyaTMD")
        self.assertEqual(UpdateLog.objects.get(commit_hash="h5").author, "Solo")
        self.assertIn("точный канон «Canon»", out.getvalue())
        self.assertIn("«KuzyaTMD / kuzyatmd» -> «KuzyaTMD»", out.getvalue())
        self.assertIn("Исправлено записей: 2", out.getvalue())
        canon.assert_called_once_with("KuzyaTMD")
        invalidate.assert_called_once()

    def test_fix_authors_ambiguous_variants_untouched(self):
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="1",
            author="alice", commit_hash="a1",
        )
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="2",
            author="Alice", commit_hash="a2",
        )
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="3",
            author="bob", commit_hash="b1",
        )
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="4",
            author="Bob", commit_hash="b2",
        )
        out = io.StringIO()
        with patch.object(sul, "canonical_author",
                          side_effect=lambda nick: "" if nick == "Alice" else "Other"), \
                patch.object(sul, "invalidate_canonical_author_cache"):
            sul.Command(stdout=out).handle(fix_authors=True)
        text = out.getvalue()
        self.assertIn("пропущено (двусмысленно): ['Alice', 'alice']", text)
        self.assertIn("пропущено (двусмысленно): ['Bob', 'bob']", text)
        self.assertIn("Исправлено записей: 0", text)
        self.assertEqual(UpdateLog.objects.get(commit_hash="a1").author, "alice")
        self.assertEqual(UpdateLog.objects.get(commit_hash="a2").author, "Alice")

    def test_backfill_details_no_repo_and_no_rows(self):
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sul, "_github_repo_slug", return_value=""):
            sul.Command(stdout=out, stderr=err).handle(backfill_details=True)
        self.assertIn("Не удалось определить GitHub-репозиторий.", err.getvalue())
        self.assertEqual(out.getvalue(), "")

        out = io.StringIO()
        with patch.object(sul, "_github_repo_slug", return_value="owner/repo"):
            sul.Command(stdout=out).handle(backfill_details=True)
        self.assertIn("Записей без подробного описания нет.", out.getvalue())

    def test_backfill_details_updates_skips_empty_and_stops_on_none(self):
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 3), description="newest",
            author="A", commit_hash="short1", details="",
        )
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 2), description="middle",
            author="A", commit_hash="short2", details="",
        )
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 1), description="oldest",
            author="A", commit_hash="short3", details="",
        )
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 4), description="has details",
            author="A", commit_hash="short4", details="kept",
        )
        UpdateLog.objects.create(
            commit_date=datetime.date(2024, 1, 5), description="blank hash",
            author="A", commit_hash="", details="",
        )
        out = io.StringIO()
        with patch.object(sul, "_github_repo_slug", return_value="owner/repo"), \
                patch.object(sul, "_resolve_full_hash",
                             side_effect=lambda h: f"full-{h}" if h == "short1" else "") as resolve, \
                patch.object(sul, "_fetch_pr_details",
                             side_effect=["PR one", "", None]) as fetch:
            sul.Command(stdout=out).handle(backfill_details=True)
        self.assertEqual(
            [c.args for c in resolve.call_args_list],
            [("short1",), ("short2",), ("short3",)],
        )
        self.assertEqual(
            [c.args for c in fetch.call_args_list],
            [("full-short1", "owner/repo"),
             ("short2", "owner/repo"),
             ("short3", "owner/repo")],
        )
        self.assertEqual(UpdateLog.objects.get(commit_hash="short1").details, "PR one")
        self.assertEqual(UpdateLog.objects.get(commit_hash="short2").details, "")
        self.assertEqual(UpdateLog.objects.get(commit_hash="short3").details, "")
        self.assertEqual(UpdateLog.objects.get(commit_hash="short4").details, "kept")
        self.assertIn("Обновлено описаний: 1 из 3", out.getvalue())

    def test_handle_interactive_no_tty(self):
        out = io.StringIO()
        commits = [self._commit("i1"), self._commit("i2")]
        fake_stdin = SimpleNamespace(isatty=lambda: False)
        with patch.object(sul, "_git_log", return_value=commits), \
                patch.object(sul, "_new_commits", return_value=commits), \
                patch.object(sul.sys, "stdin", fake_stdin):
            call_command("sync_update_log", interactive=True, stdout=out)
        self.assertIn("Нет TTY — импорт отложен: 2 коммитов", out.getvalue())
        self.assertFalse(UpdateLog.objects.exists())

    def test_handle_interactive_retry_and_selection(self):
        out = io.StringIO()
        commits = [self._commit("i1", message="feat: one"),
                   self._commit("i2", message="fix: two")]
        fake_stdin = SimpleNamespace(isatty=lambda: True)
        with patch.object(sul, "_git_log", return_value=commits), \
                patch.object(sul, "_new_commits", return_value=commits), \
                patch.object(sul.sys, "stdin", fake_stdin), \
                patch("builtins.input", side_effect=["garbage", "1"]) as inp, \
                patch.object(sul, "_create_rows", return_value=(1, 1)) as create:
            call_command("sync_update_log", interactive=True, stdout=out)
        text = out.getvalue()
        self.assertIn("Новых коммитов: 2 (всего в git: 2)", text)
        self.assertIn("1) 2024-01-02  Alice: feat: one", text)
        self.assertIn("Не разобрал ответ", text)
        self.assertIn("Добавлено 1, скрыто 1", text)
        self.assertEqual(inp.call_count, 2)
        create.assert_called_once_with(commits, {1})
