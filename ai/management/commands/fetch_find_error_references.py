"""Подтянуть правильные (эталонные) программы для групп «В чём ошибка?».

Приоритет источников (``--source=all``):
1. ``TaskSolution`` — код, реально прошедший DL через dl.ai
   (``verdict=passed`` для этого node_id и языка);
2. ``fetch_task_solution`` — образцовое решение DL (нужен ``dl_task_id``);
3. ``get_solutions_from_dl`` — правильные посылки студентов по node_id
   (админ DL видит чужие решения); берём самый короткий непустой код.

Источник сохраняется в группе (``reference_source``), поэтому страница
лаборатории может честно показать, есть ли для задачи правильная программа.
Команда идемпотентна: уже заполненный эталон не перезаписывается без
``--overwrite``. Сеть/права DL не валят всю команду — группа просто получает
предупреждение и остаётся без эталона.
"""

from __future__ import annotations

import hashlib

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from ai.integrations.dl_api_client import (
    DLApiError,
    fetch_task_info,
    fetch_task_solution,
    get_solutions_from_dl,
)
from ai.models import FindErrorCaseGroup, TaskSolution

SOURCE_CHOICES = ("all", "cache", "dl_task", "dl_solution")


def _hash(code: str) -> str:
    return hashlib.sha256((code or "").strip().encode("utf-8")).hexdigest()


def _pick_shortest_solution(solutions) -> str:
    """Самый короткий непустой ``code`` из ответа get-solutions."""
    candidates = [
        str(item.get("code") or "").strip()
        for item in solutions or ()
        if item.get("isCorrect", True) and str(item.get("code") or "").strip()
    ]
    return min(candidates, key=len) if candidates else ""


class Command(BaseCommand):
    help = "Заполнить правильные программы для групп базы «В чём ошибка?»."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dataset", default="", help="Ограничить датасетом (например odnomerny_massiv).",
        )
        parser.add_argument(
            "--group", action="append", default=[],
            help="id или source_ref группы (можно несколько раз).",
        )
        parser.add_argument(
            "--source", choices=SOURCE_CHOICES, default="all",
            help="Источник эталона (по умолчанию все по приоритету).",
        )
        parser.add_argument(
            "--session-id", default="",
            help="DLSID для DL-запросов (иначе только кэш TaskSolution).",
        )
        parser.add_argument(
            "--overwrite", action="store_true", help="Перезаписать уже заполненный эталон.",
        )
        parser.add_argument("--limit", type=int, default=0, help="Обработать не более N групп.")
        parser.add_argument("--dry-run", action="store_true", help="Только показать план.")

    def _groups(self, options):
        qs = FindErrorCaseGroup.objects.select_related("programming_language").order_by("pk")
        if options["dataset"]:
            qs = qs.filter(dataset=options["dataset"])
        refs = [str(value).strip() for value in options["group"] if str(value).strip()]
        if refs:
            ids = [int(value) for value in refs if value.isdigit()]
            text_refs = [value for value in refs if not value.isdigit()]
            qs = qs.filter(models_q(ids=ids, refs=text_refs)) if (ids or text_refs) else qs.none()
        if options["limit"] and options["limit"] > 0:
            qs = qs[: options["limit"]]
        return list(qs)

    def _from_cache(self, group) -> tuple[str, dict]:
        if not group.dl_node_id or not group.programming_language_id:
            return "", {}
        row = (
            TaskSolution.objects.filter(
                task_node_id=group.dl_node_id,
                programming_language_id=group.programming_language_id,
                file_extension=group.file_extension or ".mpc",
                verdict=TaskSolution.VERDICT_PASSED,
            )
            .exclude(code="")
            .order_by("-updated_at")
            .first()
        )
        if row is None:
            return "", {}
        return row.code.strip(), {
            "task_node_id": group.dl_node_id,
            "queue_id": row.queue_id or 0,
            "model_key": row.model_key or "",
            "model_title": row.model_title or "",
            "submitted_at": row.submitted_at.isoformat() if row.submitted_at else "",
        }

    def _ensure_task_id(self, group, session_id: str) -> None:
        if group.dl_task_id or not group.dl_node_id or not session_id:
            return
        data = fetch_task_info(
            group.dl_node_id, session_id, course_id=group.dl_course_id,
        )
        task_id = data.get("taskId")
        if task_id:
            group.dl_task_id = int(task_id)
            group.save(update_fields=["dl_task_id", "updated_at"])

    def _from_dl_task(self, group, session_id: str) -> tuple[str, dict]:
        if not session_id or not group.dl_node_id:
            return "", {}
        self._ensure_task_id(group, session_id)
        if not group.dl_task_id:
            return "", {}
        data = fetch_task_solution(
            session_id, group.dl_task_id, group.file_extension or ".mpc",
        )
        code = str(data.get("solution") or "").strip()
        if not code:
            return "", {}
        return code, {"task_id": group.dl_task_id}

    def _from_dl_solution(self, group, session_id: str) -> tuple[str, dict]:
        if not session_id or not group.dl_node_id or not group.dl_course_id:
            return "", {}
        data = get_solutions_from_dl(
            session_id,
            group.dl_course_id,
            group.dl_node_id,
            extension=(group.file_extension or ".mpc").lstrip("."),
            include_correct=True,
            include_incorrect=False,
        )
        code = _pick_shortest_solution(data.get("solutions") or ())
        if not code:
            return "", {}
        return code, {"course_id": group.dl_course_id, "node_id": group.dl_node_id}

    def _resolve(self, group, options) -> tuple[str, str, dict]:
        """(code, source, meta) по выбранному источнику/приоритету."""
        source = options["source"]
        session_id = options["session_id"]

        def attempt(kind, func):
            if kind == "cache":
                return func(group)
            return func(group, session_id)

        order = {
            "cache": ("cache",),
            "dl_task": ("dl_task",),
            "dl_solution": ("dl_solution",),
            "all": ("cache", "dl_task", "dl_solution"),
        }[source]
        funcs = {
            "cache": self._from_cache,
            "dl_task": self._from_dl_task,
            "dl_solution": self._from_dl_solution,
        }
        for kind in order:
            if kind != "cache" and not session_id:
                continue
            try:
                code, meta = attempt(kind, funcs[kind])
            except DLApiError as exc:
                self.stdout.write(self.style.WARNING(
                    f"  {group.name}: {kind} — {exc}"
                ))
                continue
            if code:
                return code, kind, meta
        return "", "", {}

    def handle(self, *args, **options):
        if options["source"] in ("dl_task", "dl_solution", "all") and not options["session_id"]:
            self.stdout.write(self.style.WARNING(
                "--session-id не задан: DL-источники пропущены, останется только кэш."
            ))
        groups = self._groups(options)
        if not groups:
            raise CommandError("Группы не найдены по заданным фильтрам.")

        filled = skipped = missing = 0
        with transaction.atomic():
            for group in groups:
                if (group.reference_code or "").strip() and not options["overwrite"]:
                    skipped += 1
                    continue
                code, source, meta = self._resolve(group, options)
                if not code:
                    missing += 1
                    self.stdout.write(f"[нет эталона] {group.name}")
                    continue
                filled += 1
                self.stdout.write(
                    f"[эталон] {group.name}: {source}, {len(code)} символов"
                )
                if options["dry_run"]:
                    continue
                group.reference_code = code
                group.reference_source = source
                group.reference_meta = meta
                group.reference_hash = _hash(code)
                group.reference_updated_at = timezone.now()
                group.save(update_fields=[
                    "reference_code", "reference_source", "reference_meta",
                    "reference_hash", "reference_updated_at", "updated_at",
                ])
            if options["dry_run"]:
                transaction.set_rollback(True)

        if options["dry_run"]:
            self.stdout.write(self.style.WARNING("Dry-run: изменения не сохранены."))
        self.stdout.write(self.style.SUCCESS(
            f"Готово: с эталоном {filled}, уже были {skipped}, без эталона {missing}."
        ))


def models_q(*, ids, refs):
    """Q-объект «id в ids ИЛИ source_ref в refs» (без отдельного импорта Q)."""
    from django.db.models import Q

    query = Q()
    if ids:
        query |= Q(pk__in=ids)
    if refs:
        query |= Q(source_ref__in=refs)
    return query
