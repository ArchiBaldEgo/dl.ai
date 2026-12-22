"""Тесты для management-команды prune_request_logs."""

from datetime import timedelta
from io import StringIO

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from ai.models import AIPinnedBatchRun, AIRequestLog


class PruneRequestLogsCommandTests(TestCase):
    def _make_log(self, days_ago):
        return AIRequestLog.objects.create(
            sent_at=timezone.now() - timedelta(days=days_ago),
            status=AIRequestLog.STATUS_SUCCESS,
            mode=AIRequestLog.MODE_CHAT,
            source=AIRequestLog.SOURCE_WEBSOCKET,
        )

    def test_dry_run_counts_old_rows_without_deleting(self):
        old = self._make_log(400)
        fresh = self._make_log(10)
        out = StringIO()
        call_command("prune_request_logs", "--days", "365", "--dry-run", stdout=out)
        text = out.getvalue()
        self.assertIn("Старше 365 дн.: 1 записей", text)
        self.assertIn("Dry-run: ничего не удалено.", text)
        self.assertTrue(AIRequestLog.objects.filter(pk=old.pk).exists())
        self.assertTrue(AIRequestLog.objects.filter(pk=fresh.pk).exists())

    def test_default_without_yes_does_not_delete(self):
        old = self._make_log(400)
        out = StringIO()
        call_command("prune_request_logs", stdout=out)
        text = out.getvalue()
        self.assertIn("Старше 365 дн.: 1 записей", text)
        self.assertIn("Удаление не выполнено: добавьте --yes", text)
        self.assertTrue(AIRequestLog.objects.filter(pk=old.pk).exists())

    def test_yes_deletes_only_old_rows(self):
        old = self._make_log(400)
        fresh = self._make_log(10)
        out = StringIO()
        call_command("prune_request_logs", "--days", "365", "--yes", stdout=out)
        text = out.getvalue()
        self.assertIn("Удалено: 1/1", text)
        self.assertIn("Готово: удалено 1 записей.", text)
        self.assertFalse(AIRequestLog.objects.filter(pk=old.pk).exists())
        self.assertTrue(AIRequestLog.objects.filter(pk=fresh.pk).exists())

    def test_days_clamped_to_minimum_one(self):
        old = self._make_log(2)
        out = StringIO()
        call_command("prune_request_logs", "--days", "0", "--dry-run", stdout=out)
        text = out.getvalue()
        self.assertIn("Старше 1 дн.: 1 записей", text)
        self.assertTrue(AIRequestLog.objects.filter(pk=old.pk).exists())

        out = StringIO()
        call_command("prune_request_logs", "--days", "-5", "--dry-run", stdout=out)
        self.assertIn("Старше 1 дн.: 1 записей", out.getvalue())

    def test_batch_clamped_and_deletes_in_batches(self):
        for _ in range(105):
            self._make_log(5)
        out = StringIO()
        call_command(
            "prune_request_logs",
            "--days", "1",
            "--batch", "2",
            "--yes",
            stdout=out,
        )
        text = out.getvalue()
        # --batch 2 зажимается до 100 → два прохода: 100/105 и 105/105.
        self.assertIn("Старше 1 дн.: 105 записей", text)
        self.assertIn("Удалено: 100/105", text)
        self.assertIn("Удалено: 105/105", text)
        self.assertIn("Готово: удалено 105 записей.", text)
        self.assertEqual(AIRequestLog.objects.count(), 0)

    def test_pinned_rows_are_not_deleted(self):
        user = get_user_model().objects.create_user(
            username="prune-user", password="x"
        )
        pinned = self._make_log(400)
        unpinned = self._make_log(400)
        fresh = self._make_log(5)
        AIPinnedBatchRun.objects.create(user=user, log=pinned)

        out = StringIO()
        call_command("prune_request_logs", "--days", "365", "--yes", stdout=out)
        text = out.getvalue()
        self.assertIn("Старше 365 дн.: 1 записей", text)
        self.assertIn("Готово: удалено 1 записей.", text)
        self.assertTrue(AIRequestLog.objects.filter(pk=pinned.pk).exists())
        self.assertFalse(AIRequestLog.objects.filter(pk=unpinned.pk).exists())
        self.assertTrue(AIRequestLog.objects.filter(pk=fresh.pk).exists())
        self.assertTrue(AIPinnedBatchRun.objects.filter(log=pinned).exists())

    def test_nothing_to_delete(self):
        self._make_log(1)
        out = StringIO()
        call_command("prune_request_logs", "--days", "365", "--yes", stdout=out)
        text = out.getvalue()
        self.assertIn("Старше 365 дн.: 0 записей", text)
        self.assertIn("Готово: удалено 0 записей.", text)
        self.assertEqual(AIRequestLog.objects.count(), 1)
