"""Удаление старых записей журнала AIRequestLog (retention).

Журнал растёт быстрее всего остального: каждая пара ARM/лаборатории и каждый
чат-запрос пишут строку с тяжёлыми текстами. Команда удаляет строки старше
``--days`` пакетами, не трогая закреплённые прогоны (``AIPinnedBatchRun``).

Примеры::

    python manage.py prune_request_logs --days 365 --dry-run
    python manage.py prune_request_logs --days 365 --yes
"""

from __future__ import annotations

from datetime import timedelta

from django.core.management.base import BaseCommand
from django.utils import timezone

from ai.models import AIPinnedBatchRun, AIRequestLog


class Command(BaseCommand):
    help = "Удалить старые записи AIRequestLog пакетами (retention)."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=365, help="Хранить последние N дней.")
        parser.add_argument("--batch", type=int, default=5000, help="Размер пакета удаления.")
        parser.add_argument("--dry-run", action="store_true", help="Только посчитать.")
        parser.add_argument("--yes", action="store_true", help="Подтвердить удаление.")

    def handle(self, *args, **options):
        days = max(1, int(options["days"]))
        batch = max(100, int(options["batch"]))
        cutoff = timezone.now() - timedelta(days=days)
        pinned_ids = AIPinnedBatchRun.objects.values_list("log_id", flat=True)
        qs = AIRequestLog.objects.filter(sent_at__lt=cutoff).exclude(id__in=pinned_ids)
        total = qs.count()
        self.stdout.write(
            f"Старше {days} дн.: {total} записей (порог {cutoff:%Y-%m-%d %H:%M})."
        )
        if options["dry_run"]:
            self.stdout.write(self.style.WARNING("Dry-run: ничего не удалено."))
            return
        if not options["yes"]:
            self.stdout.write(self.style.WARNING(
                "Удаление не выполнено: добавьте --yes (или --dry-run для проверки)."
            ))
            return

        deleted = 0
        while True:
            ids = list(qs.values_list("id", flat=True)[:batch])
            if not ids:
                break
            count, _ = AIRequestLog.objects.filter(id__in=ids).delete()
            deleted += count
            self.stdout.write(f"Удалено: {deleted}/{total}")
        self.stdout.write(self.style.SUCCESS(f"Готово: удалено {deleted} записей."))
