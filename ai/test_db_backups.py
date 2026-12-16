"""Тесты страницы «Бэкапы БД» (ai/admin/db_backups.py)."""

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import RequestFactory, TestCase

from ai.admin.db_backups import admin_db_backup_download_view, admin_db_backups_view
from ai.admin.permissions import add_user_to_builtin_ai_group
from ai.constants import BUILTIN_GROUP_DEVELOPER, BUILTIN_GROUP_PROMPT_DEV
from ai.models import AIAccessGroup, AIDbBackupDownload


class _AdminRequestMixin:
    """Request с сессией, провижненным пользователем и admin_fresh_auth."""

    def _admin_request(self, user, method="get", path="/ai/admin/db-backups/", data=None):
        from django.contrib.messages.middleware import MessageMiddleware
        from django.contrib.sessions.middleware import SessionMiddleware

        request = getattr(self.factory, method)(path, data=data or {})
        SessionMiddleware(lambda req: None).process_request(request)
        MessageMiddleware(lambda req: None).process_request(request)
        request.user = user
        request._ai_provisioned_user = user
        request.session["admin_fresh_auth"] = True
        request._dont_enforce_csrf_checks = True
        return request


class DbBackupsAdminTests(_AdminRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self._tmp = tempfile.TemporaryDirectory()
        self.backup_dir = Path(self._tmp.name)
        self._env = patch.dict(os.environ, {"DB_BACKUP_DIR": str(self.backup_dir)})
        self._env.start()
        self.addCleanup(self._env.stop)
        self.addCleanup(self._tmp.cleanup)

    def _make_user(self, username, **extra):
        return self.user_model.objects.create_user(
            username=username, password="x", **extra
        )

    def _developer_user(self):
        user = self._make_user("db-backups-dev")
        add_user_to_builtin_ai_group(user, BUILTIN_GROUP_DEVELOPER)
        return user

    def _create_backup(self, name, mtime, content=b"dump"):
        path = self.backup_dir / name
        path.write_bytes(content)
        os.utime(path, (mtime, mtime))
        return path

    def _get_page(self, user):
        request = self._admin_request(user)
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            return admin_db_backups_view(request)

    def _download(self, user, filename):
        request = self._admin_request(
            user,
            method="post",
            path=f"/ai/admin/db-backups/{filename}/download/",
        )
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            return admin_db_backup_download_view(request, filename=filename)

    # --- доступ ---

    def test_access_only_superuser_and_developer_group(self):
        self._create_backup("dl_ai_db_20261214_040000.sql.gz", 300)
        plain = self._make_user("db-backups-plain")
        staff = self._make_user("db-backups-staff", is_staff=True)
        prompt_dev = self._make_user("db-backups-pd")
        add_user_to_builtin_ai_group(prompt_dev, BUILTIN_GROUP_PROMPT_DEV)
        developer = self._developer_user()
        superuser = self._make_user(
            "db-backups-super", is_superuser=True, is_staff=True
        )

        # Юзер вне админки вообще (без page.admin/staff) получает редирект
        # на вход админки; staff и «Разработчик промптов» в админку допущены,
        # но на странице бэкапов получают 403.
        self.assertEqual(self._get_page(plain).status_code, 302)
        self.assertEqual(self._get_page(staff).status_code, 403)
        self.assertEqual(self._get_page(prompt_dev).status_code, 403)
        self.assertEqual(self._get_page(developer).status_code, 200)
        self.assertEqual(self._get_page(superuser).status_code, 200)

    def test_access_key_granted_to_developer_group(self):
        group = AIAccessGroup.objects.get(name=BUILTIN_GROUP_DEVELOPER)
        self.assertTrue(
            group.permissions.filter(key="page.db_backups").exists(),
            "миграция 0114 должна выдать page.db_backups группе «Разработчик»",
        )
        prompt_dev = AIAccessGroup.objects.get(name=BUILTIN_GROUP_PROMPT_DEV)
        self.assertFalse(
            prompt_dev.permissions.filter(key="page.db_backups").exists(),
            "«Разработчику промптов» полные дампы БД не выдаются",
        )

    def test_download_denied_for_unauthorized_user(self):
        self._create_backup("dl_ai_db_20261214_040000.sql.gz", 300)
        staff = self._make_user("db-backups-staff-dl", is_staff=True)
        response = self._download(staff, "dl_ai_db_20261214_040000.sql.gz")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(AIDbBackupDownload.objects.count(), 0)

    # --- список версий ---

    def test_lists_only_three_newest_versions(self):
        self._create_backup("dl_ai_db_20261130_040000.sql.gz", 100)
        self._create_backup("dl_ai_db_20261207_040000.sql.gz", 200)
        self._create_backup("dl_ai_db_20261214_040000.sql.gz", 300)
        self._create_backup("dl_ai_db_20261221_040000.sql.gz", 400)
        self._create_backup("not-a-backup.sql.gz", 500)
        response = self._get_page(self._developer_user())
        html = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertIn("dl_ai_db_20261221_040000.sql.gz", html)
        self.assertIn("dl_ai_db_20261214_040000.sql.gz", html)
        self.assertIn("dl_ai_db_20261207_040000.sql.gz", html)
        self.assertNotIn("dl_ai_db_20261130_040000.sql.gz", html)
        self.assertNotIn("not-a-backup.sql.gz", html)

    # --- скачивание и отчёт ---

    def test_download_returns_file_and_records_report(self):
        name = "dl_ai_db_20261214_040000.sql.gz"
        self._create_backup(name, 300, content=b"backup-bytes")
        developer = self._developer_user()

        response = self._download(developer, name)
        self.assertEqual(response.status_code, 200)
        self.assertIn("attachment", response["Content-Disposition"])
        self.assertIn(name, response["Content-Disposition"])
        body = b"".join(response.streaming_content)
        response.close()
        self.assertEqual(body, b"backup-bytes")

        entry = AIDbBackupDownload.objects.get()
        self.assertEqual(entry.user_id, developer.pk)
        self.assertEqual(entry.filename, name)
        self.assertEqual(entry.username, developer.username)
        self.assertTrue(entry.user_full_name)
        self.assertIsNotNone(entry.downloaded_at)

        html = self._get_page(developer).content.decode()
        self.assertIn(name, html)
        self.assertIn(entry.user_full_name, html)

    def test_download_rejects_unknown_and_older_files(self):
        self._create_backup("dl_ai_db_20261130_040000.sql.gz", 100)
        for idx, ts in enumerate(("20261207_040000", "20261214_040000", "20261221_040000")):
            self._create_backup(f"dl_ai_db_{ts}.sql.gz", 200 + idx)
        developer = self._developer_user()

        for filename in (
            "dl_ai_db_20261130_040000.sql.gz",  # четвёртый, вне топа-3
            "../dl_ai_db_20261221_040000.sql.gz",
            "dl_ai_db_20261221_040000.sql.gz.bak",
            "missing.sql.gz",
        ):
            response = self._download(developer, filename)
            self.assertEqual(response.status_code, 404, filename)
        self.assertEqual(AIDbBackupDownload.objects.count(), 0)

    def test_download_get_not_allowed(self):
        name = "dl_ai_db_20261214_040000.sql.gz"
        self._create_backup(name, 300)
        developer = self._developer_user()
        request = self._admin_request(
            developer, method="get", path=f"/ai/admin/db-backups/{name}/download/"
        )
        with patch("ai.admin.site.get_external_user_id_from_request", return_value="12345"):
            response = admin_db_backup_download_view(request, filename=name)
        self.assertEqual(response.status_code, 405)
        self.assertEqual(AIDbBackupDownload.objects.count(), 0)

    def test_report_shows_previous_downloads(self):
        name = "dl_ai_db_20261214_040000.sql.gz"
        self._create_backup(name, 300)
        developer = self._developer_user()
        AIDbBackupDownload.objects.create(
            user=developer,
            external_user_id="777",
            username=developer.username,
            user_full_name="Иванов Иван",
            filename=name,
        )
        html = self._get_page(developer).content.decode()
        self.assertIn("Иванов Иван", html)
        self.assertIn("DL id: 777", html)
        self.assertIn(name, html)
        self.assertIn("Всего скачиваний: 1", html)
