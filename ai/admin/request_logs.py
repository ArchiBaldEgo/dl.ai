# ai/admin/request_logs.py
"""Логи запросов к AI-моделям: admin view и кастомная страница списка."""

import logging
import re
import time
from datetime import datetime

from django.contrib import admin
from django.core.paginator import Paginator
from django.db.models import Count, Min, Q
from .site import ai_admin_site
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.template.response import TemplateResponse
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.http import urlencode
from django.views.decorators.http import require_POST

from ai.core.constants import DL_DEFAULT_COURSE_ID, MOSCOW_TZ
from ai.integrations.dl_api_client import (
    DLApiError,
    DLApiUnavailable,
    DLForbiddenError,
    DLServerError,
    DLTaskNotFoundError,
    DLUnauthorizedError,
    dl_error_response,
    fetch_task_info,
)
from ai.core.http_utils import resolve_dl_session_id
from ..models import (
    AIModelTestResult,
    AIModelTestRun,
    AIRequestLog,
    AIUserModel,
    AIPinnedBatchRun,
    ExternalDLAccount,
    PromptLabResult,
    PromptLabRun,
    Task,
)
from ai.runners.prompt_lab_runner import run_scope_names
from ..templatetags.ai_duration import format_human_duration
from ai.services.model_health import get_runtime_model_handlers
from ..services.education_backfill import schedule_education_backfill
from ..services.education_directory import (
    education_title_maps,
    group_info,
    school_info,
)
from ..services.msk_time import msk_day_bounds, parse_date
from ..services.task_registry import (  # DRY: единственное определение — в task_registry
    EXTENSION_TO_LANG,
    dl_task_url,
)
from ..services.user_models import (
    format_model_names,
    user_model_filter_choices,
    user_model_labels_for_names,
)
from ..services.user_search import flat_user_q, identity_matches
from .permissions import can_access_arm, can_access_logs, is_staff_or_superuser, logs_scope_is_own_user
from .search import UniversalUserSearchMixin

logger = logging.getLogger(__name__)

# Run id из message batch-лога ("Batch solve run <uuid4 hex>"; лог попарного
# перезапуска нерешённых пар: "Batch solve rerun <uuid4 hex>" — воркер
# arm_runner._run_batch_job_worker с rerun=True). Единственная копия паттерна:
# отсюда его читают _batch_run_id_from_log и все потребители.
_BATCH_RUN_ID_RE = re.compile(r"Batch solve (?:rerun|run) ([0-9a-f]{32})")
# Строгий формат run_id для AJAX-обновления счётчиков: только 32 hex-символа
# (uuid4().hex из arm_runner), иначе мусор в query уходит в БД.
_RUN_ID_HEX_RE = re.compile(r"^[0-9a-f]{32}$")


def _batch_run_id_from_log(log):
    """Run id batch-прогона из записи журнала или None.

    Сначала — индексированная колонка ``AIRequestLog.batch_run_id`` (её пишет
    arm_runner при старте прогона). Для ЛЕГАСИ-записей (созданных до
    миграции) — фолбэк на разбор текста message.
    """
    stored = (getattr(log, "batch_run_id", "") or "").strip()
    if stored:
        return stored
    m = _BATCH_RUN_ID_RE.search(log.message or "")
    return m.group(1) if m else None


def _lab_run_id_from_log(log):
    """Run id прогона «Пакетного поиска ошибок» или None.

    Только индексная колонка ``lab_run_id``: пер-ячеечные legacy-записи
    (mode=prompt_debug) в журнале не агрегируются — новая схема пишет ОДНУ
    запись на прогон, как «Пакетное решение».
    """
    return (getattr(log, "lab_run_id", "") or "").strip() or None


def _is_lab_run_log(log):
    """True для записи прогона «Пакетного поиска ошибок»."""
    return (
        log.source == AIRequestLog.SOURCE_ARM
        and log.mode == AIRequestLog.MODE_FIND_ERROR_BATCH
        and _lab_run_id_from_log(log) is not None
    )



# Отображение статуса batch-прогона (AIModelTestRun.status) в журналах:
# по требованиям только «Выполнен» / «Прерван»; running — переходное
# «Выполняется…». AIRequestLog.status (Success/Error) в БД не меняется —
# это только слой отображения.
_BATCH_RUN_STATUS_DISPLAY = {
    "completed": "Выполнен",
    "cancelled": "Прерван",
    "failed": "Прерван",
    "running": "Выполняется…",
    "paused": "Пауза",
}


def batch_run_status_display(status):
    """«Выполнен» / «Прерван» (failed тоже прерван — не доведён до конца)."""
    return _BATCH_RUN_STATUS_DISPLAY.get(status, "")


# Статус PromptLabRun в журнале: отображение и CSS-класс (живые счётчики
# красят ячейку тем же классом, что серверный рендер строки).
_LAB_RUN_STATUS_DISPLAY = {
    "completed": "Выполнен",
    "cancelled": "Прерван",
    "failed": "Ошибка",
    "running": "Выполняется…",
    "paused": "Пауза",
}


def lab_run_status_display(status):
    return _LAB_RUN_STATUS_DISPLAY.get(status, "")


def lab_run_status_class(status):
    if status in ("completed", "success"):
        return "ai-recent-logs-ok"
    if status in ("running", "paused"):
        return "ai-recent-logs-neutral"
    return "ai-recent-logs-err"


def run_name_for(run):
    """Название прогона из AIModelTestRun.run_name (фолбэк — старый run_params).

    Нет прогона / пустое название → "—".
    """
    if not run:
        return "—"
    return run.run_name or (run.run_params or {}).get("run_name") or "—"


def run_finish_meta(run):
    """«Окончание» и «Общее время» завершённого прогона — для инлайн-блоков
    «Прогон» в списках журнала и «Настройки ИИ-приложения».

    run is None / не завершён (finished_at пуст) → пустые строки: шаблон
    покажет «—» (default/|| срабатывают и на пустой строке). Форматирование —
    единый хелпер format_human_duration («1 ч 27 мин» / «12 мин 3 с» / «45 с»).
    """
    finished_at = run.finished_at if run else None
    if not finished_at:
        return {"run_finished_at": "", "run_duration_display": ""}
    duration = (finished_at - run.started_at).total_seconds() if run.started_at else None
    return {
        "run_finished_at": timezone.localtime(finished_at, MOSCOW_TZ).strftime("%d.%m.%Y %H:%M:%S"),
        "run_duration_display": format_human_duration(duration),
    }


def batch_run_status_class(status):
    """CSS-класс статуса пакетного прогона — как в admin/ai/_ai_batch_row.html.

    Живое обновление цифр (admin_request_logs_counters_view) красит ячейку
    статуса тем же классом, что серверный рендер строки: completed — зелёный,
    running/paused — нейтральный, cancelled/failed — красный.
    """
    if status in ("completed", "success"):
        return "ai-recent-logs-ok"
    if status in ("running", "paused"):
        return "ai-recent-logs-neutral"
    return "ai-recent-logs-err"


def _parse_date(value: str) -> str:
    """Return ``value`` only if it is a real ``YYYY-MM-DD`` date, else "".

    Defensive: malformed inputs (including the ``"['']"`` string that the old
    ``urlencode`` without ``doseq`` leaked into pagination links) never reach the
    ORM ``__date__gte`` lookup, which would otherwise raise ``ValidationError``
    and 500 the page.
    """
    value = (value or "").strip()
    if not value:
        return ""
    try:
        datetime.strptime(value, "%Y-%m-%d")
    except ValueError:
        return ""
    return value


def _apply_date_range(qs, date_from: str, date_to: str):
    """Фильтр журнала по периоду «от и до» (МСК) — ДИАПАЗОН по ``sent_at``.

    Раньше здесь стоял ``sent_at__date__gte/lte``: такой lookup вычисляет
    выражение по каждой строке и НЕ использует индекс (в Postgres). Теперь
    границы — полуночи МСК в UTC, и фильтр индекс-хостильный (см. индексы
    ``ai_request_log_*_sent_idx`` в ai/models.py).

    Пустая/мусорная граница = «нет ограничения» (её раньше отсекал
    ``_parse_date``, поэтому 500 на мусоре не возвращается).
    """
    from ..services.msk_time import parse_date, msk_day_bounds

    if date_from:
        start = parse_date(date_from)
        if start is not None:
            day_start, _ = msk_day_bounds(start)
            qs = qs.filter(sent_at__gte=day_start)
    if date_to:
        end = parse_date(date_to)
        if end is not None:
            _, day_end = msk_day_bounds(end)
            qs = qs.filter(sent_at__lte=day_end)
    return qs


def _scope_logs_qs(qs, user):
    """Журнал с учётом строгого фильтра «только свои» для prompt_developer."""
    if logs_scope_is_own_user(user):
        return qs.filter(user=user)
    return qs


def _log_is_publicly_pinned(log_id):
    """Чужой лог доступен разработчику промптов, если он ЗАКРЕПЛЁН кем-либо.

    Закреплённые пакетные решения — общая витрина (страница
    /ai/admin/pinned-runs/): закрепление делает запись журнала публично
    открываемой — не только снапшот-развёрткой, но и детальной страницей,
    JSON-деталями и XLSX (ТЗ 2026-10-19). Не закреплённую чужую запись
    скуп «только свои» по-прежнему прячет.
    """
    return AIPinnedBatchRun.objects.filter(log_id=log_id).exists()


def _get_scoped_log(request, log_id, json_errors=True, allow_pinned=True):
    """Запись журнала с учётом «только свои» (prompt_developer).

    Возвращает ``(log, error_response)``: ровно одно из двух не ``None``.
    404 — записи нет; 403 — разработчику чужую запись смотреть нельзя.
    ИСКЛЮЧЕНИЕ: закреплённая кем-либо запись — общая витрина, отдаётся для
    ЧИТАЮЩИХ эндпоинтов (детальная страница, детали JSON, XLSX); мутирующие
    (resend/rerun) зовут с ``allow_pinned=False`` — чужое не перезапускает
    модель (см. ``_log_is_publicly_pinned``).
    ``json_errors=True`` — JsonResponse (AJAX-эндпоинты), иначе
    HttpResponseForbidden (HTML-страница деталей).
    """
    log = AIRequestLog.objects.filter(pk=log_id).first()
    if log is None:
        error = JsonResponse({"error": "Запись журнала не найдена"}, status=404)
        return None, error if json_errors else HttpResponseForbidden("Запись журнала не найдена")
    if logs_scope_is_own_user(request.user) and log.user_id != request.user.pk:
        if not (allow_pinned and _log_is_publicly_pinned(log_id)):
            message = "Доступны только собственные запросы"
            error = JsonResponse({"error": message}, status=403)
            return None, error if json_errors else HttpResponseForbidden(message)
    return log, None


class AIRequestLogAdmin(UniversalUserSearchMixin, admin.ModelAdmin):
    list_display = (
        "sent_at_display",
        "received_at_display",
        "sender_display",
        "programming_language_name",
        "topic_name_display",
        "task_display",
        "prompt_name",
        "model_names_display",
        "status",
        "mode_display",
        "duration_seconds_display",
    )
    list_filter = ("status", "mode", "programming_language_name", "sent_at")
    # «Show counts» — COUNT(*) на каждый вариант фильтра: на самом большом
    # журнале это самая дорогая часть загрузки списка. Модуль не зарегистрирован
    # в ai_admin_site, но флаг ставим и здесь, чтобы его нельзя было включить
    # в медленном виде, зарегистрировав как есть.
    show_facets = admin.ShowFacets.NEVER
    search_fields = (
        "external_user_id",
        "username",
        "user_full_name",
        "message",
        "programming_language_name",
        "topic_name",
        "prompt_name",
        "task_name",
    )
    # Журнал хранит денормализованные ФИО/логин/DL-id: id и ФИО в любом
    # порядке разрешаются через справочник User.
    user_search_flat_fields = ("external_user_id", "username", "user_full_name")
    date_hierarchy = "sent_at"
    ordering = ("-sent_at",)
    readonly_fields = [f.name for f in AIRequestLog._meta.fields]

    def get_queryset(self, request):
        # Оборона в глубину: ModelAdmin-URL и так закрыт для не-staff
        # (has_module_permission ниже), но queryset всё равно ограничиваем.
        return _scope_logs_qs(super().get_queryset(request), request.user)

    def has_module_permission(self, request):
        return can_access_logs(request) and is_staff_or_superuser(request.user)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        # Разработчикам препромтов журнал доступен только на чтение,
        # и только свои записи — удаление только staff/superuser.
        return is_staff_or_superuser(request.user)

    def sent_at_display(self, obj):
        return _format_moscow_datetime(obj.sent_at)
    sent_at_display.short_description = "Отправлен"

    def received_at_display(self, obj):
        return _format_moscow_datetime(obj.received_at)
    received_at_display.short_description = "Получен"

    def sender_display(self, obj):
        """Return sender full name with DL ID as a clickable link."""
        name = obj.user_full_name or obj.username or ""
        ext_id = obj.external_user_id or ""
        if name and ext_id:
            return f'{name} <a href="https://dl.gsu.by/report.asp?id={ext_id}" target="_blank" rel="noopener">[{ext_id}]</a>'
        if ext_id:
            return f'<a href="https://dl.gsu.by/report.asp?id={ext_id}" target="_blank" rel="noopener">[{ext_id}]</a>'
        return name or "—"
    sender_display.short_description = "Кто отправлял"
    sender_display.allow_tags = True

    def model_names_display(self, obj):
        return ", ".join(obj.model_names or []) or "—"
    model_names_display.short_description = "Модель"

    def programming_language_name(self, obj):
        return obj.programming_language_name or "—"
    programming_language_name.short_description = "Язык программирования"

    def topic_name_display(self, obj):
        return obj.topic_name or "—"
    topic_name_display.short_description = "Тема"

    def task_display(self, obj):
        """Имя задачи; пользовательская ссылка в DL — всегда с cid (дерево
        задач: курс записи или единственное дерево DL, см. dl_task_url)."""
        if obj.task_node_id:
            name = obj.task_name or str(obj.task_node_id)
            url = dl_task_url(obj.task_node_id, getattr(obj, "course_id", None))
            if url:
                return f'<a href="{url}" target="_blank" rel="noopener">{name}</a>'
            return name
        return obj.task_name or "—"
    task_display.short_description = "Задача"
    task_display.allow_tags = True

    def prompt_name(self, obj):
        return obj.prompt_name or "—"
    prompt_name.short_description = "Промпт"

    def duration_seconds_display(self, obj):
        if obj.duration_seconds is None:
            return "—"
        return str(round(obj.duration_seconds))
    duration_seconds_display.short_description = "Время ответа, с"

    def mode_display(self, obj):
        return obj.get_mode_display() or "—"
    mode_display.short_description = "Режим"


def _format_moscow_datetime(value):
    if not value:
        return "—"
    local = timezone.localtime(value, MOSCOW_TZ)
    return local.strftime("%d.%m.%Y:%H:%M:%S")


# ── ЕДИНЫЙ контракт строки журнала ────────────────────────────────────────
# «Журнал запросов» — ОДНА таблица: обычные запросы и пакетные прогоны в
# одном списке, одна шапка (admin/ai/_ai_journal_head.html), 11 колонок.
# Контракт строки — общий набор ключей: то, чего нет у данного вида строки,
# заполняется пустыми значениями (шаблон покажет «—»).

_JOURNAL_ROW_DEFAULTS = {
    "id": 0,
    "is_batch": False,
    "is_lab": False,
    "log": None,
    "external_user_id": "",
    "sender_display": "—",
    "sent_at": None,
    "received_at": None,
    "mode_display": "—",
    "run_name": "",
    "course_id": None,
    "file_extension": "",
    "programming_language_name": "—",
    "topic_display": "—",
    "prompt_display": "—",
    "prompt_id": None,
    "prompts": [],
    "model_display": "—",
    "models": [],
    "solved": None,
    "failed": None,
    "total_pairs": None,
    "status": "",
    "status_display": "—",
    "status_class": "err",
    "run_status": "",
    "run_status_display": "—",
    "duration_display": "—",
    "run_duration_display": "—",
    # Колонка «Время»: у обычного запроса — время ответа, у пакета — время
    # прогона.
    "time_display": "—",
    "detail_url": "",
    "snapshot_url": "",
    "pinned": False,
    "pin_url": "",
    "is_own": False,
    "pin_authors": "",
    "run_id": "",
    "lab_run_id": "",
    "lab_page_url": "",
    "cases_total": 0,
    "cases_done": 0,
    "cases_exact": 0,
    "cases_errors": 0,
    "cases_unscored": 0,
    "cases_invalid": 0,
    "topics": [],
    "topics_display": "—",
}


def _journal_row(row):
    """Дополнить строку журнала недостающими ключами единого контракта."""
    merged = dict(_JOURNAL_ROW_DEFAULTS)
    merged.update(row)
    return merged


def build_recent_log_rows(request, limit=5):
    """Контекст-хелпер: последние N записей журнала для встраивания в другую
    страницу (напр. «Настройки ИИ-приложения»).

    Возвращает ОДИН список ``recent_logs`` — обычные запросы и пакетные
    прогоны ВМЕСТЕ (в журнале они в одной таблице, контракт строки общий).
    Свежие сверху. Если у пользователя нет доступа к журналу — список пустой
    и ``can_view_logs`` False.
    """
    can_view = can_access_logs(request)
    rows = []
    if can_view:
        qs = _scope_logs_qs(AIRequestLog.objects.all(), request.user).order_by("-sent_at")
        logs = list(qs[: max(0, int(limit))])
        rows = [entry["row"] for entry in build_journal_rows(request, logs)]
    return {
        "recent_logs": rows,
        "recent_logs_limit": limit,
        "can_view_logs": can_view,
        # Полный журнал: там есть поиск/фильтры по всему журналу. Ссылка ведёт
        # на страницу журнала с фокусом на поле поиска (см. шаблон настроек).
        "logs_search_url": "/ai/admin/ai/request_logs/",
        # Для {% timezone moscow_tz %} в aiappsettings_change_form.html —
        # тот же контракт, что у admin_request_logs_view.
        "moscow_tz": MOSCOW_TZ,
    }


def build_log_table_row(log, user_model_labels=None):
    """Строка таблицы обычных запросов журнала.

    Контракт — ЕДИНЫЙ для журнала (обычный запрос И пакетный прогон в одной
    таблице): набор ключей ``_JOURNAL_ROW_DEFAULTS``. Разметка строки —
    admin/ai/_ai_log_row.html (колонки пакета у обычной строки пустые).

    ``user_model_labels`` — карта ``User_<pk>`` → подпись, собранная один раз
    на страницу (``build_journal_rows``), чтобы не делать запрос на строку.
    """
    models = list(log.model_names or [])
    model_display = format_model_names(models, user_model_labels)
    duration_display = (
        str(round(log.duration_seconds)) if log.duration_seconds is not None else "—"
    )
    return _journal_row({
        "id": log.id,
        "is_batch": False,
        "log": log,
        "external_user_id": log.external_user_id or "",
        "sender_display": log.user_full_name or log.username or "—",
        "sent_at": log.sent_at,
        "received_at": log.received_at,
        "mode_display": log.get_mode_display() or "—",
        "programming_language_name": log.programming_language_name or "—",
        "topic_display": log.topic_name or "—",
        "prompt_display": log.prompt_name or "—",
        "prompt_id": log.prompt_id,
        # Имена-синонимы прежнего контракта (старые шаблоны/тесты читают их).
        "topic_name": log.topic_name or "—",
        "prompt_name": log.prompt_name or "—",
        "model_names": model_display,
        "model_display": model_display,
        "status": log.status,
        "status_display": log.get_status_display(),
        "status_class": "ok" if log.status == "success" else "err",
        "duration_display": duration_display,
        # Колонка «Время» журнала (у пакета — время прогона).
        "time_display": duration_display,
        "detail_url": f"/ai/admin/ai/request_logs/{log.id}/",
    })


def build_journal_rows(request, logs, batch_contexts=None):
    """Строки журнала запросов — обычные запросы И пакетные прогоны ВМЕСТЕ.

    Одна таблица (ТЗ: «в журнале запросов ВСЁ должно быть в одной таблице»):
    порядок — как в переданном ``logs`` (свежие сверху), вид строки определяет
    ``is_batch``. Контракт строки — единый (``_JOURNAL_ROW_DEFAULTS``).

    ``batch_contexts`` — карта контекстов прогона (``_batch_log_row_contexts``);
    если не передана, пакетные строки определяются по самому логу.
    """
    logs = list(logs)
    if not logs:
        return []
    if batch_contexts is None:
        batch_contexts = _batch_log_row_contexts(logs, user=request.user)
    batch_logs = [log for log in logs if batch_contexts.get(log.pk) is not None]
    batch_by_log = {
        row["id"]: row
        for row in (build_batch_rows_for_logs(request, batch_logs) if batch_logs else [])
    }
    lab_logs = [log for log in logs if _is_lab_run_log(log)]
    lab_by_log = {
        row["id"]: row
        for row in (build_lab_rows_for_logs(request, lab_logs) if lab_logs else [])
    }
    # Один запрос на всю страницу: сырые ключи User_<pk> → «Название — ФИО
    # (личная)». Иначе журнал показывал технический ключ в каждой строке.
    user_model_labels = user_model_labels_for_names(
        name for log in logs for name in (log.model_names or [])
    )
    entries = []
    for log in logs:
        batch = batch_contexts.get(log.pk)
        if batch is not None:
            row = batch_by_log.get(log.pk)
            if row is None:
                # Прогон стёрт из БД — строки нет; обычную запись не покажем.
                continue
            # Счётчики задач прогона (для развёртки) — из контекста журнала.
            row.setdefault("tasks_total", batch.get("tasks_total", 0))
            row.setdefault("tasks_solved_count", batch.get("tasks_solved_count", 0))
            row.setdefault("tasks_unsolved_count", batch.get("tasks_unsolved_count", 0))
            entries.append({"log": log, "batch": batch, "row": row, "is_batch": True})
        elif log.pk in lab_by_log:
            entries.append({
                "log": log, "batch": None, "lab": True,
                "row": lab_by_log[log.pk], "is_batch": False, "is_lab": True,
            })
        else:
            entries.append({
                "log": log, "batch": None,
                "row": build_log_table_row(log, user_model_labels), "is_batch": False,
            })
    return entries

def build_batch_rows_for_logs(request, logs, pinned_log_ids=None):
    """Лёгкие строки batch-прогонов для списка записей журнала.

    Общий хелпер «Последних пакетных решений» на «Настройке ИИ-приложения» и
    страницы «Закреплённые пакетные решения»: для каждой batch-записи журнала
    — шапка прогона (AIModelTestRun) + count-агрегат результатов, без текстов;
    развёртка результатов — лениво, AJAX по snapshot_url. Для каждого прогона
    проставляется флаг ``pinned`` (закреплён ли текущим пользователем).

    ``pinned_log_ids`` — уже известный набор закреплений текущего пользователя
    (страница «Закреплённые» читает пины и так): передаётся, чтобы не делать
    повторный запрос к AIPinnedBatchRun. None — вычислить самим.
    """

    run_ids = {}
    for log in logs:
        run_hex = _batch_run_id_from_log(log)
        if run_hex:
            run_ids[log.pk] = run_hex
    runs = {
        r.run_id: r
        for r in AIModelTestRun.objects.filter(run_id__in=set(run_ids.values()))
    }
    if pinned_log_ids is None:
        pinned_log_ids = set(
            AIPinnedBatchRun.objects.filter(user=request.user, log_id__in=[l.pk for l in logs])
            .values_list("log_id", flat=True)
        ) if logs else set()
    # Сводка по результатам прогонов — count-запросом, без текстов;
    # семантика как в _build_batch_report (total/solved/failed).
    counters = {}
    first_ext = {}
    if run_ids:
        for row in (
            AIModelTestResult.objects
            .filter(run__run_id__in=set(run_ids.values()))
            .values("run__run_id")
            .annotate(
                total=Count("pk"),
                solved=Count("pk", filter=Q(verdict=AIModelTestResult.VERDICT_SOLVED)),
                failed=Count("pk", filter=Q(verdict=AIModelTestResult.VERDICT_FAILED)),
            )
        ):
            counters[row["run__run_id"]] = row
        # file_extension строки — первый непустой снимок результата прогона
        # (тот же приоритет, что в _build_batch_log_snapshot).
        # Раньше тянулись ВСЕ непустые снимки прогона, а в словарь попадал
        # первый — на прогоне с сотней пар это сотня строк впустую. Теперь:
        # Min(pk) по прогону → точечная выборка нужных строк.
        ext_first_pks = {}
        for row in (
            AIModelTestResult.objects
            .filter(run__run_id__in=set(run_ids.values()))
            .exclude(file_extension_snapshot="")
            .values("run__run_id")
            .annotate(first_pk=Min("pk"))
        ):
            ext_first_pks[row["run__run_id"]] = row["first_pk"]
        if ext_first_pks:
            for row in (
                AIModelTestResult.objects
                .filter(pk__in=list(ext_first_pks.values()))
                .values("run__run_id", "file_extension_snapshot")
            ):
                first_ext.setdefault(row["run__run_id"], row["file_extension_snapshot"])
    # Темы/промпты/модели прогона — из СНИМКОВ пар (topic_name_snapshot,
    # prompt_id/prompt_name, model_title): если при запуске тему/промпт не
    # выбирали, в логе их нет, а фактически задействованные знаем по парам.
    # distinct() по нужным полям — тянуть тексты ответов не нужно.
    topics_by_run = {}
    prompts_by_run = {}
    models_by_run = {}
    for row in (
        AIModelTestResult.objects
        .filter(run__run_id__in=set(run_ids.values()))
        .values("run__run_id", "topic_name_snapshot", "prompt_id", "prompt_name", "model_title")
        .distinct()
    ):
        run_key = row["run__run_id"]
        topic = (row["topic_name_snapshot"] or "").strip()
        if topic:
            topics_by_run.setdefault(run_key, [])
            if topic not in topics_by_run[run_key]:
                topics_by_run[run_key].append(topic)
        if row["prompt_id"] and (row["prompt_name"] or "").strip():
            bucket = prompts_by_run.setdefault(run_key, {})
            bucket.setdefault(row["prompt_id"], row["prompt_name"].strip())
        title = (row["model_title"] or "").strip()
        if title:
            bucket_models = models_by_run.setdefault(run_key, [])
            if title not in bucket_models:
                bucket_models.append(title)
    rows = []
    for log in logs:
        run_hex = run_ids.get(log.pk)
        run = runs.get(run_hex) if run_hex else None
        counter = counters.get(run_hex, {})
        run_status = run.status if run else ""
        # Тема/промпт прогона: сначала ВЫБРАННОЕ при запуске (тема/промпт
        # формы), затем — фактически задействованные (снимки пар). Если при
        # запуске ничего не выбирали, остаются только снимки.
        run_topics = list(topics_by_run.get(run_hex, []))
        run_prompts = list((prompts_by_run.get(run_hex) or {}).items())
        if run is not None:
            run_topic = (run.topic_name or "").strip()
            if run_topic and run_topic not in run_topics:
                run_topics.insert(0, run_topic)
            run_prompt_name = (run.prompt_name or "").strip()
            if run.prompt_id and run_prompt_name and run.prompt_id not in dict(run_prompts):
                run_prompts.insert(0, (run.prompt_id, run_prompt_name))
        finish_meta = run_finish_meta(run)
        rows.append(_journal_row({
            "id": log.id,
            "is_batch": True,
            "log": log,
            "sent_at": log.sent_at,
            "received_at": (
                timezone.localtime(log.received_at).strftime("%d.%m.%Y %H:%M:%S")
                if log.received_at else "—"
            ),
            "sender_display": log.user_full_name or log.username or "—",
            "external_user_id": log.external_user_id or "",
            "status": log.status,
            # Статус прогона («Выполнен»/«Прерван»); прогон стёрт из БД →
            # старое отображение по записи журнала.
            "run_status_display": batch_run_status_display(run_status) or log.get_status_display(),
            # Колонка «Статус» общего журнала — статус прогона.
            "status_display": batch_run_status_display(run_status) or log.get_status_display(),
            # Сырой статус прогона — для класса цвета в шаблоне
            # (прогон стёрт из БД → старый статус записи журнала).
            "run_status": run_status or log.status,
            # Колонки «Окончание/Время» — тот же хелпер, что в журнале
            # (прогон не завершён → пустые строки, шаблон покажет «—»).
            **finish_meta,
            # Колонка «Время» общего журнала — время прогона.
            "time_display": finish_meta.get("run_duration_display") or "—",
            "run_name": run_name_for(run),
            "run_id": run_hex or "",
            # batch | prompt_debug — развёртка строки прячет «Повторить
            # прогон» у отладки промтов.
            "run_type": run.run_type if run else "",
            "course_id": run.course_id if run else None,
            "file_extension": first_ext.get(run_hex, ""),
            # Тема/промпт/модели прогона (из снимков пар + выбранного при
            # запуске) — для краткой формы журнала: если при запуске их не
            # выбирали, показываем реально задействованные (все, через запятую).
            "topics": run_topics,
            # Готовая строка для колонки «Тема» (шаблон не склеивает сам).
            "topics_display": ", ".join(run_topics) if run_topics else "—",
            "prompts": [
                {"id": pid, "name": name}
                for pid, name in run_prompts
            ],
            "models": models_by_run.get(run_hex, []),
            # Единый контракт строки журнала: те же колонки, что у обычного
            # запроса (тема/промпт/модель/время) — чтобы строка пакета в общей
            # таблице не отличалась набором данных.
            "mode_display": log.get_mode_display() or "—",
            "topic_display": ", ".join(run_topics) if run_topics else "—",
            "prompt_display": ", ".join(name for _pid, name in run_prompts) or "—",
            "prompt_id": run_prompts[0][0] if run_prompts else None,
            "model_display": ", ".join(models_by_run.get(run_hex, [])) or "—",
            # Язык прогона — по расширению (EXTENSION_TO_LANG — тот же
            # источник, что и в форме запуска).
            "programming_language_name": (
                EXTENSION_TO_LANG.get(first_ext.get(run_hex, ""), "") or "—"
            ),
            "total_pairs": counter.get("total"),
            "solved": counter.get("solved"),
            "failed": counter.get("failed"),
            "detail_url": f"/ai/admin/ai/request_logs/{log.id}/",
            # Полные результаты — лениво, AJAX-ом по клику: страница
            # настроек больше не встраивает снапшоты в HTML.
            "snapshot_url": f"/ai/admin/ai/request_logs/{log.id}/batch-snapshot/",
            # Закреплён ли прогон текущим пользователем (★ кнопки на страницах)
            # и адрес переключения (POST, см. pinned.py).
            "pinned": log.pk in pinned_log_ids,
            "pin_url": f"/ai/admin/ai/request_logs/{log.id}/pin/",
        }))
    return rows


def _pin_author_name(user) -> str:
    """Читаемое имя автора закрепления (для метки чужого ★)."""
    name = user.get_full_name() if hasattr(user, "get_full_name") else ""
    return name.strip() or user.username


def build_lab_rows_for_logs(request, logs):
    """Лёгкие строки прогонов «Пакетного поиска ошибок» для журнала.

    Одна запись журнала = один прогон (как у «Пакетного решения»). Цифры —
    count-агрегат PromptLabResult без текстов; развёртка (сводка по моделям,
    статистика кодов ошибок и сетка кейсов) — лениво по ``snapshot_url``.

    Колонка «Кейсы/Пары» показывает «точных/всего»; title поясняет состав.
    ★-закрепление («Избранное») — то же, что у «Пакетного решения»:
    AIPinnedBatchRun ссылается на запись журнала, поэтому lab-прогоны
    закрепляются тем же переключателем.
    """
    run_ids = {}
    for log in logs:
        run_id = _lab_run_id_from_log(log)
        if run_id:
            run_ids[log.pk] = run_id
    if not run_ids:
        return []

    pins_by_log = {}
    pinned_log_ids = set()
    if logs:
        pins = (
            AIPinnedBatchRun.objects
            .filter(log_id__in=[log.pk for log in logs])
            .select_related("user")
        )
        for pin in pins:
            pins_by_log.setdefault(pin.log_id, []).append(pin)
            if pin.user_id == request.user.pk:
                pinned_log_ids.add(pin.log_id)

    runs = {
        run.run_id: run
        for run in PromptLabRun.objects
        .filter(run_id__in=set(run_ids.values()))
        .select_related("import_batch")
    }
    counters = {}
    for row in (
        PromptLabResult.objects
        .filter(run__run_id__in=set(run_ids.values()))
        .values("run__run_id")
        .annotate(
            total=Count("pk"),
            errors=Count("pk", filter=Q(status=PromptLabResult.STATUS_ERROR)),
            exact=Count("pk", filter=Q(exact_match=True)),
            scored=Count("pk", filter=Q(metrics_status="scored")),
            unscored=Count("pk", filter=Q(metrics_status="unscored")),
            invalid=Count(
                "pk", filter=Q(metrics_status=PromptLabResult.METRICS_INVALID),
            ),
        )
    ):
        counters[row["run__run_id"]] = row

    rows = []
    for log in logs:
        run_hex = run_ids.get(log.pk)
        if not run_hex:
            continue
        run = runs.get(run_hex)
        counter = counters.get(run_hex, {})
        run_status = run.status if run else ""
        finish_meta = run_finish_meta(run)
        course_id = None
        if run is not None and run.import_batch is not None:
            try:
                course_id = int((run.import_batch.params or {}).get("course_id") or 0) or None
            except (TypeError, ValueError):
                course_id = None
        prompt_name = ((run.prompt_name if run else log.prompt_name) or "по умолчанию")
        language_name, topic_name = (
            run_scope_names(run) if run is not None else ("—", "—")
        )
        run_label = (
            (run.run_name if run is not None else "")
            or f"Поиск ошибок: {prompt_name}"
        )
        model_titles = (
            list(run.model_titles or []) if run is not None
            else list(log.model_names or [])
        )
        prompt_id = run.prompt_id_snapshot if run is not None else log.prompt_id
        prompt_entries = (
            [{"id": prompt_id, "name": prompt_name}]
            if prompt_id and prompt_name else []
        )
        cases_total = run.case_count if run is not None else (counter.get("total") or 0)
        rows.append(_journal_row({
            "id": log.id,
            "is_lab": True,
            "log": log,
            "sent_at": log.sent_at,
            "received_at": (
                timezone.localtime(log.received_at, MOSCOW_TZ).strftime("%d.%m.%Y %H:%M:%S")
                if log.received_at else "—"
            ),
            "sender_display": log.user_full_name or log.username or "—",
            "external_user_id": log.external_user_id or "",
            "status": log.status,
            "run_status": run_status or log.status,
            "run_status_display": lab_run_status_display(run_status) or log.get_status_display(),
            "status_display": lab_run_status_display(run_status) or log.get_status_display(),
            "run_name": run_label,
            "run_id": run_hex,
            "lab_run_id": run_hex,
            "course_id": course_id,
            "file_extension": "",
            **finish_meta,
            "time_display": finish_meta.get("run_duration_display") or "—",
            "mode_display": log.get_mode_display() or "—",
            "programming_language_name": language_name,
            "topics_display": topic_name,
            "prompt_display": prompt_name,
            "prompt_id": prompt_id,
            "prompts": prompt_entries,
            "model_display": ", ".join(model_titles) or "—",
            "models": model_titles,
            "cases_total": cases_total,
            "cases_done": counter.get("total") or 0,
            "cases_exact": counter.get("exact") or 0,
            "cases_scored": counter.get("scored") or 0,
            "cases_errors": counter.get("errors") or 0,
            "cases_unscored": counter.get("unscored") or 0,
            "cases_invalid": counter.get("invalid") or 0,
            # Совместимость с общей шапкой («Пары»): точных / всего кейсов.
            "total_pairs": cases_total,
            "solved": counter.get("exact") or 0,
            "failed": max(0, cases_total - (counter.get("exact") or 0)),
            "detail_url": f"/ai/admin/ai/request_logs/{log.id}/",
            "snapshot_url": f"/ai/admin/ai/request_logs/{log.id}/lab-snapshot/",
            "lab_page_url": f"/ai/admin/arm/find-error/?run_id={run_hex}",
            # ★ «Избранное» — тот же контракт, что у batch-строк.
            "is_own": log.user_id == request.user.pk,
            "pinned": log.pk in pinned_log_ids,
            "pin_url": f"/ai/admin/ai/request_logs/{log.id}/pin/",
            "pin_authors": ", ".join(
                _pin_author_name(pin.user)
                for pin in pins_by_log.get(log.pk, ())
            ),
        }))
    return rows


def admin_request_log_detail_json_view(request, log_id):
    """JSON-детали записи журнала для ленивой развёртки на «Настройке ИИ».

    Клик по строке блока «Последние запросы» на странице «Настройка
    ИИ-приложения» подтягивает полный текст запроса/ответа/ошибки (в HTML
    страницы они не вшиты — как и batch-снапшоты, они могут быть большими).
    Права — те же, что у журнала: can_access_logs + «только свои» для
    prompt_developer (_get_scoped_log).
    """
    if request.method != "GET":
        return JsonResponse({"ok": False, "error": "Метод не поддерживается"}, status=405)
    if not can_access_logs(request):
        return HttpResponseForbidden("Access denied")

    log, error = _get_scoped_log(request, log_id)
    if log is None:
        return error

    is_batch = _is_batch_solve_log(log)
    run = None
    if is_batch:
        run_hex = _batch_run_id_from_log(log)
        run = AIModelTestRun.objects.filter(run_id=run_hex).first() if run_hex else None

    return JsonResponse({
        "ok": True,
        "log": {
            "id": log.id,
            "source_display": log.get_source_display() or "—",
            "mode_display": log.get_mode_display() or "—",
            "status_display": log.get_status_display(),
            "model_names": format_model_names(log.model_names),
            "tokens": log.tokens,
            "duration_seconds": log.duration_seconds,
            "sent_at": timezone.localtime(log.sent_at).strftime("%d.%m.%Y %H:%M:%S"),
            "received_at": (
                timezone.localtime(log.received_at).strftime("%d.%m.%Y %H:%M:%S")
                if log.received_at else "—"
            ),
            "sender": (
                log.user_full_name or log.username or "—"
            ),
            "external_user_id": log.external_user_id or "",
            "programming_language_name": log.programming_language_name or "—",
            "topic_name": log.topic_name or "—",
            "prompt_name": log.prompt_name or "—",
            "prompt_id": log.prompt_id,
            "task_node_id": log.task_node_id,
            "task_name": log.task_name or "",
            # Для batch-записей тексты не отдаём (могут быть десятки МБ;
            # результаты прогона — через batch-snapshot в блоке выше).
            "message": log.message or "",
            "response_text": "" if is_batch else (log.response_text or ""),
            "is_batch": is_batch,
            "error_message": log.error_message or "",
            "detail_url": f"/ai/admin/ai/request_logs/{log.id}/",
            "run_name": run_name_for(run) if run else "",
            "run_status_display": batch_run_status_display(run.status) if run else "",
            # Время окончания и общее время завершённого прогона (инлайн-блок
            # «Прогон» в развёртке «Последних запросов»; не завершён → «—»).
            **run_finish_meta(run),
        },
    })


def build_recent_batch_rows(request, limit=5):
    """Контекст-хелпер: последние N batch-solve прогонов (для страницы
    «Настройки ИИ-приложения»).

    Отбирает записи журнала пакетного решения и отладки промтов (source="arm",
    mode=batch_solve|solve|prompt_debug, sentinel "Batch solve run|rerun <hex>"
    в message — у prompt_debug он же) с учётом ограничения видимости
    («только свои» для prompt_developer).

    Строка — ЛЁГКАЯ: шапка прогона (один запрос AIModelTestRun) и
    count-агрегат результатов (AIModelTestResult) — без текстов решений:
    раньше полные снапшоты (results + report) встраивались в HTML страницы
    через {% json_script %} и большой прогон раздувал её до ~6 МБ. Теперь
    развёртка грузится ЛЕНИВО по клику — AJAX GET на ``snapshot_url`` →
    ``admin_batch_snapshot_view`` (тот же формат снапшота, что потребляет
    window.ArmBatchResults на /arm/solve/).

    Возвращает словарь для ``extra_context``: ``recent_batch_runs`` (список
    лёгких строк), ``recent_batch_limit`` и ``moscow_tz``.
    """
    can_view = can_access_logs(request)
    rows = []
    if can_view:
        qs = (
            _scope_logs_qs(AIRequestLog.objects.all(), request.user)
            .filter(source="arm", mode__in=("batch_solve", "solve", "prompt_debug"))
            # Batch-запись отмечается ИНДЕКСИРОВАННОЙ колонкой
            # batch_run_id (её пишет arm_runner). Раньше признаком был
            # message__icontains="Batch solve " — полный scan по всему журналу
            # на КАЖДУЮ загрузку «Настройки ИИ-приложения».
            .exclude(batch_run_id="")
            .order_by("-sent_at")
        )
        logs = list(qs[: max(0, int(limit))])
        # ЛЕГАСИ-записи (до миграции): у них batch_run_id пуст, признак — в
        # тексте message. Достраиваем выборку по тексту только если новых
        # записей не хватило (иначе — лишний scan на каждой загрузке).
        if len(logs) < max(0, int(limit)):
            legacy_qs = (
                _scope_logs_qs(AIRequestLog.objects.all(), request.user)
                .filter(source="arm", mode__in=("batch_solve", "solve", "prompt_debug"))
                .filter(batch_run_id="")
                .filter(message__icontains="Batch solve ")
                .order_by("-sent_at")
            )
            seen = {log.pk for log in logs}
            for log in legacy_qs:
                if len(logs) >= max(0, int(limit)):
                    break
                if log.pk in seen:
                    continue
                logs.append(log)
        rows = build_batch_rows_for_logs(request, logs)
    return {
        "recent_batch_runs": rows,
        "recent_batch_limit": limit,
        "moscow_tz": MOSCOW_TZ,
    }


def admin_batch_snapshot_view(request, log_id):
    """AJAX-снапшот результатов пакетного прогона по записи журнала.

    Ленивая загрузка для страницы «Настройки ИИ-приложения» и «Закреплённых
    пакетных решений»: полные результаты (results + report) не встраиваются
    в HTML страницы, а подтягиваются по клику на строку. Права — как у журнала
    (can_access_logs + скоуп «только свои»), ОДНО исключение (ТЗ 2026-10-19):
    ЗАКРЕПЛЁННЫЕ чужие записи журнала отдаются и промпт-разработчику —
    закреплённые решения суть общая витрина (страница /ai/admin/pinned-runs/).
    Не закреплённую чужую запись скуп journals по-прежнему прячет (404).
    Формат — тот же ``_build_batch_log_snapshot``, что потребляет
    window.ArmBatchResults на /arm/solve/.
    """
    if not can_access_logs(request):
        return HttpResponseForbidden("Access denied")
    log = _scope_logs_qs(AIRequestLog.objects.filter(pk=int(log_id)), request.user).first()
    if log is None:
        # Скуп «только свои» (prompt_developer) чужую запись прячет; но если на
        # неё есть хоть одно закрепление — это общая витрина: отдаём снапшот.
        if not _log_is_publicly_pinned(int(log_id)):
            return JsonResponse({"error": "not-found"}, status=404)
        log = AIRequestLog.objects.filter(pk=int(log_id)).first()
    if log is None or not _is_batch_solve_log(log):
        return JsonResponse({"error": "not-found"}, status=404)
    snapshot = _build_batch_log_snapshot(log)
    if snapshot is None:
        # Прогон стёрт из БД — развёртка недоступна (как и раньше).
        return JsonResponse({"error": "run-not-found"}, status=404)
    return JsonResponse(snapshot)


def admin_lab_snapshot_view(request, log_id):
    """AJAX-снапшот прогона «Пакетного поиска ошибок» для развёртки журнала.

    Возвращает тот же снапшот, что поллит страница лаборатории (сводка по
    моделям + статистика кодов + сетка кейсов), плюс каталог подписей кодов.
    Права — как у журнала (can_access_logs + скоуп «только свои»).
    """
    if not can_access_logs(request):
        return HttpResponseForbidden("Access denied")
    log = _scope_logs_qs(AIRequestLog.objects.filter(pk=int(log_id)), request.user).first()
    if log is None or not _is_lab_run_log(log):
        return JsonResponse({"error": "not-found"}, status=404)

    from ai.runners.prompt_lab_runner import get_prompt_lab_snapshot
    from ..services.find_error_catalog import get_error_catalog

    run_hex = _lab_run_id_from_log(log)
    # Идущий прогон: считаем отчёт по текущим результатам (клик по строке —
    # один запрос), чтобы сводка/коды обновлялись и до финализации.
    snapshot = get_prompt_lab_snapshot(run_hex, light=True, compute_report=True)
    if snapshot is None:
        return JsonResponse({"error": "run-not-found"}, status=404)
    return JsonResponse({
        "ok": True,
        "snapshot": snapshot,
        # Подписи кодов — единственный источник (services/find_error_catalog).
        "error_catalog": {
            str(code): label for code, label in get_error_catalog().items()
        },
    })


def admin_lab_counters_view(request):
    """Живые счётчики строк «Пакетного поиска ошибок» в журнале.

    Аналог admin_request_logs_counters_view для PromptLabRun: пока прогон
    идёт, клиент правит ТОЛЬКО цифры уже отрисованной строки (не
    перезапрашивает таблицу). run_ids — 32 hex через запятую.
    """
    if not can_access_logs(request):
        return HttpResponseForbidden("Access denied")
    if request.method != "GET":
        return JsonResponse({"ok": False, "error": "Метод не поддерживается"}, status=405)

    wanted = []
    for raw in (request.GET.get("run_ids") or "").split(","):
        run_hex = raw.strip().lower()
        if _RUN_ID_HEX_RE.match(run_hex) and run_hex not in wanted:
            wanted.append(run_hex)
    wanted = wanted[:100]
    if not wanted:
        return JsonResponse({"ok": True, "runs": {}})

    visible_logs = list(
        _scope_logs_qs(
            AIRequestLog.objects.filter(lab_run_id__in=wanted), request.user,
        ).only("lab_run_id", "received_at", "status")
    )
    logs_by_run = {log.lab_run_id: log for log in visible_logs if log.lab_run_id}
    visible_runs = set(logs_by_run)
    if not visible_runs:
        return JsonResponse({"ok": True, "runs": {}})

    runs = {
        run.run_id: run
        for run in PromptLabRun.objects.filter(run_id__in=visible_runs)
    }
    counters = {}
    for row in (
        PromptLabResult.objects
        .filter(run__run_id__in=visible_runs)
        .values("run__run_id")
        .annotate(
            total=Count("pk"),
            errors=Count("pk", filter=Q(status=PromptLabResult.STATUS_ERROR)),
            exact=Count("pk", filter=Q(exact_match=True)),
            scored=Count("pk", filter=Q(metrics_status="scored")),
        )
    ):
        counters[row["run__run_id"]] = row

    payload = {}
    for run_hex, log in logs_by_run.items():
        run = runs.get(run_hex)
        counter = counters.get(run_hex, {})
        run_status = run.status if run else ""
        finish_meta = run_finish_meta(run)
        payload[run_hex] = {
            "total": counter.get("total") or 0,
            "errors": counter.get("errors") or 0,
            "exact": counter.get("exact") or 0,
            "scored": counter.get("scored") or 0,
            "cases_total": run.case_count if run else 0,
            "status": run_status,
            "status_display": lab_run_status_display(run_status) or log.get_status_display(),
            "status_class": lab_run_status_class(run_status or log.status),
            "received_at": (
                timezone.localtime(log.received_at, MOSCOW_TZ).strftime("%d.%m.%Y %H:%M:%S")
                if log.received_at else ""
            ),
            "time_display": finish_meta.get("run_duration_display") or "",
            "finished": bool(run and run.finished_at),
        }
    return JsonResponse({"ok": True, "runs": payload})


def admin_request_logs_counters_view(request):
    """Живые счётчики пакетных строк журнала — AJAX-обновление цифр.

    Страницы «Журнал запросов» и «Настройка ИИ-приложения» показывают
    пакетные прогоны общей строкой (_ai_batch_row.html): «Пары» (решено /
    не решено / всего), статус и время. Пока прогон идёт, эти числа меняются;
    страница опрашивает эндпоинт раз в несколько секунд и правит ТОЛЬКО
    цифры в уже отрисованных строках (static/admin/ai/request_logs/live.js) —
    без замены таблицы, чтобы не схлопывать раскрытые развёртки.

    Параметр ``run_ids`` — 32 hex-символа через запятую (data-run-id строк).
    Права — как у журнала: прогон отдаётся, только если пользователю видна
    его batch-запись (prompt_developer видит лишь свои). Невалидные id и
    неизвестные/невидимые прогоны просто отсутствуют в ответе.
    """
    if not can_access_logs(request):
        return HttpResponseForbidden("Access denied")
    if request.method != "GET":
        return JsonResponse({"ok": False, "error": "Метод не поддерживается"}, status=405)

    wanted = []
    for raw in (request.GET.get("run_ids") or "").split(","):
        run_hex = raw.strip().lower()
        if _RUN_ID_HEX_RE.match(run_hex) and run_hex not in wanted:
            wanted.append(run_hex)
    wanted = wanted[:100]
    if not wanted:
        return JsonResponse({"ok": True, "runs": {}})

    # Страница опрашивает эндпоинт раз в несколько секунд; 5-секундный кэш
    # склеивает одновременные опросы (и повторные заходы) без видимой
    # задержки цифр. Ключ — пользователь + набор прогонов: чужой прогон
    # prompt_developer'а в чужой ответ не попадёт.
    from django.core.cache import cache

    from ..services.cache_epochs import cache_key as perf_cache_key, perf_cache_ttl

    counters_cache_key = perf_cache_key(
        "request_logs_counters", request.user.pk, ",".join(wanted),
    )
    counters_ttl = perf_cache_ttl(5)
    if counters_ttl:
        cached_payload = cache.get(counters_cache_key)
        if cached_payload is not None:
            return JsonResponse(cached_payload)

    # Видимость — через batch-запись журнала (та же скоуп-функция, что у
    # страницы): чужой прогон prompt_developer не получит даже счётчиков.
    visible_logs = list(
        _scope_logs_qs(
            AIRequestLog.objects.filter(batch_run_id__in=wanted), request.user,
        ).only("batch_run_id", "received_at", "status")
    )
    logs_by_run = {log.batch_run_id: log for log in visible_logs if log.batch_run_id}
    visible_runs = set(logs_by_run)
    if not visible_runs:
        return JsonResponse({"ok": True, "runs": {}})

    runs = {
        run.run_id: run
        for run in AIModelTestRun.objects.filter(run_id__in=visible_runs)
    }
    # Count-агрегат — один запрос на все строки (без текстов решений).
    counters = {}
    for row in (
        AIModelTestResult.objects
        .filter(run__run_id__in=visible_runs)
        .values("run__run_id")
        .annotate(
            total=Count("pk"),
            solved=Count("pk", filter=Q(verdict=AIModelTestResult.VERDICT_SOLVED)),
            failed=Count("pk", filter=Q(verdict=AIModelTestResult.VERDICT_FAILED)),
        )
    ):
        counters[row["run__run_id"]] = row

    payload = {}
    for run_hex, log in logs_by_run.items():
        run = runs.get(run_hex)
        counter = counters.get(run_hex, {})
        # Статус: у найденного прогона — его, у стёртого из БД — статус
        # записи журнала (как в build_batch_rows_for_logs).
        run_status = run.status if run else ""
        status_key = run_status or log.status
        finish_meta = run_finish_meta(run)
        payload[run_hex] = {
            "total": counter.get("total") or 0,
            "solved": counter.get("solved") or 0,
            "failed": counter.get("failed") or 0,
            "status": run_status,
            "status_display": (
                batch_run_status_display(run_status) or log.get_status_display()
            ),
            "status_class": batch_run_status_class(status_key),
            "received_at": (
                timezone.localtime(log.received_at, MOSCOW_TZ).strftime("%d.%m.%Y %H:%M:%S")
                if log.received_at else ""
            ),
            "time_display": finish_meta.get("run_duration_display") or "",
            "finished": bool(run and run.finished_at),
        }
    response_payload = {"ok": True, "runs": payload}
    if counters_ttl:
        cache.set(counters_cache_key, response_payload, counters_ttl)
    return JsonResponse(response_payload)


def admin_daily_report_view(request):
    """Дневной отчёт журнала: студенты × сегодняшняя активность (МСК).

    День — календарный по МСК (00:00–23:59). Строка — студент (внешний
    dl-аккаунт или локальный юзер): фамилия, время последней отправки (без
    даты), последняя тема и промпт, последний режим («какой чат») и
    сколько всего запросов за сегодня. Клик по колонке «Запросов»
    разворачивает свёрнутый список всех его записей дня — данные уже в
    HTML страницы, второго запроса не нужно.

    Права — как у журнала (can_access_logs + скоуп «только свои» для
    prompt_developer). ARM-прогоны (source=arm) — операторские пакетные
    запуски, а не активность студентов, в отчёт не попадают.
    """
    if not can_access_logs(request):
        return HttpResponseForbidden("Access denied")

    # Период «от и до» (МСК). Пустые границы = сегодняшний день (по умолчанию).
    # Границы — полуночи МСК в UTC (единый хелпер ai/services/msk_time.py):
    # sent_at в БД хранится в UTC, а __date__-фильтр по sent_at ломает индекс
    # (индекс-хостильный отказ).
    date_from = _parse_date(request.GET.get("date_from", ""))
    date_to = _parse_date(request.GET.get("date_to", ""))
    start_utc, end_utc = msk_day_bounds()
    if date_from:
        parsed_from = parse_date(date_from)
        if parsed_from is not None:
            start_utc, _ = msk_day_bounds(parsed_from)
    if date_to:
        parsed_to = parse_date(date_to)
        if parsed_to is not None:
            _, end_utc = msk_day_bounds(parsed_to)
    # Подписи периода — по МСК (границы храним в UTC).
    now_msk = timezone.localtime(timezone.now(), MOSCOW_TZ)
    start_msk = timezone.localtime(start_utc, MOSCOW_TZ)
    end_msk = timezone.localtime(end_utc, MOSCOW_TZ)
    # .only() — без message/response_text: тексты тяжёлые, отчёту не нужны.
    # .iterator(chunk_size=...) — строки дня читаются порциями, а не одной
    # материализованной выборкой (пик памяти на «тяжёлый» день ниже; набор
    # строк и HTML те же).
    logs = (
        _scope_logs_qs(AIRequestLog.objects.all(), request.user)
        .exclude(source=AIRequestLog.SOURCE_ARM)
        .filter(
            sent_at__gte=start_utc,
            sent_at__lte=end_utc,
        )
        .only(
            "id", "sent_at", "external_user_id", "username", "user_full_name",
            "topic_id", "topic_name", "prompt_id", "prompt_name", "mode",
            "status", "model_names",
        )
        .order_by("sent_at")
    )

    students = {}
    day_model_names = []
    for log in logs.iterator(chunk_size=2000):
        day_model_names.extend(log.model_names or [])
        key = log.external_user_id or f"local:{log.username or '?'}"
        rec = students.get(key)
        if rec is None:
            rec = students[key] = {
                "display_name": log.user_full_name or log.username or key,
                "external_user_id": log.external_user_id or "",
                "count": 0,
                "last": None,
                "requests": [],
            }
        rec["count"] += 1
        rec["last"] = log
        rec["requests"].append(log)

    # Карта личных моделей — одна на весь день (отчёт может содержать
    # сотни запросов, отдельный запрос на строку недопустим).
    user_model_labels = user_model_labels_for_names(day_model_names)

    def _request_row(log):
        return {
            # Ссылка на детальный лог (та же страница, что из журнала запросов).
            "log_id": log.id,
            "time": timezone.localtime(log.sent_at, MOSCOW_TZ).strftime("%H:%M:%S"),
            "mode": log.get_mode_display() or "—",
            "topic": log.topic_name or "—",
            "prompt": log.prompt_name or "—",
            "model": format_model_names(log.model_names, user_model_labels),
            "status": log.get_status_display() or log.status or "—",
            "status_class": "ok" if log.status == AIRequestLog.STATUS_SUCCESS else "err",
        }

    rows = []
    for rec in students.values():
        last = rec["last"]
        rows.append({
            "display_name": rec["display_name"],
            "external_user_id": rec["external_user_id"],
            "last_sent": timezone.localtime(last.sent_at, MOSCOW_TZ).strftime("%H:%M"),
            "last_topic": last.topic_name or "—",
            "last_prompt": last.prompt_name or "—",
            "last_mode": last.get_mode_display() or "—",
            "count": rec["count"],
            # Все записи дня, новые сверху (журнал тоже читается сверху вниз).
            "requests": [_request_row(l) for l in reversed(rec["requests"])],
        })
    # По фамилии — алфавит, без учёта регистра.
    rows.sort(key=lambda r: (r["display_name"].casefold(), r["last_sent"]))

    # === «Буквенная информация» + фильтры по группе и вузу/школе ===
    # Названия берутся из данных DL: ExternalDLAccount.education_*_name
    # (DL сам отдаёт schoolName/groupName — docs/dl-rest-api.json 1.4.2), а если
    # названия у конкретного студента нет — из ручного справочника
    # DLEducationName (education_directory — единственный читатель модели);
    # привязка студента → ExternalDLAccount: один запрос по внешним id дня.
    schools, groups, groups_school = education_title_maps()
    external_ids = [r["external_user_id"] for r in rows if r["external_user_id"]]
    accounts = {
        acc.external_user_id: acc
        for acc in ExternalDLAccount.objects.filter(external_user_id__in=external_ids)
        .only(
            "external_user_id", "education_school_id", "education_school_kind",
            "education_school_no", "education_group_mask_id",
            "education_school_name", "education_group_name",
        )
    } if external_ids else {}
    # Названий у части студентов ещё нет (залогинились до появления
    # EducationInfo в DL API) — дозагружаем их В ФОНЕ: страница не ждёт DL,
    # названия появятся в следующем открытии отчёта.
    try:
        schedule_education_backfill([
            acc.external_user_id for acc in accounts.values()
            if not (acc.education_school_name or "").strip()
            or not (acc.education_group_name or "").strip()
        ])
    except Exception:  # noqa: BLE001 — дозагрузка не должна ломать отчёт
        logger.exception("education backfill scheduling failed")
    for row in rows:
        account = accounts.get(row["external_user_id"])
        # Школа — school_info c фолбэком «школа от группы» (группа знает
        # своё заведение, у студента поле может быть пустым); группа — map.
        # *_key / *_has_title — сырой ID из DL и признак «названия нет»:
        # по ключу фильтруем (ввод ID работает), по отсутствию названия
        # честно пишем «нет названия».
        school_title, school_key, school_has_title = school_info(schools, groups_school, account)
        group_title, group_key, group_has_title = group_info(groups, account)
        row["school_title"] = school_title
        row["school_key"] = school_key
        row["school_has_title"] = school_has_title
        row["group_title"] = group_title
        row["group_key"] = group_key
        row["group_has_title"] = group_has_title

    # GET-фильтры — СВОБОДНЫЙ ввод: подстрока отображаемого названия ИЛИ
    # сырого ID из DL (регистронезависимо). ФИО — тоже подстрока.
    # Фильтр применяется к уже отсортированным строкам — порядок сохраняется.
    student_filter = (request.GET.get("student") or "").strip()
    group_filter = (request.GET.get("group") or "").strip()
    school_filter = (request.GET.get("school") or "").strip()
    if student_filter:
        # id / «Фамилия Имя» / «Имя Фамилия» / «Фамилия И.» — общий матчер.
        rows = [
            r for r in rows
            if identity_matches(
                student_filter,
                texts=(r["display_name"],),
                ids=(r["external_user_id"],),
            )
        ]
    if group_filter:
        needle = group_filter.casefold()
        rows = [
            r for r in rows
            if needle in r["group_title"].casefold() or needle in r["group_key"].casefold()
        ]
    if school_filter:
        needle = school_filter.casefold()
        rows = [
            r for r in rows
            if needle in r["school_title"].casefold() or needle in r["school_key"].casefold()
        ]

    context = {
        **ai_admin_site.each_context(request),
        "title": "DL.AI: Отчёт по пользователям",
        "date_label": (
            now_msk.strftime("%d.%m.%Y")
            if not (date_from or date_to)
            else f"{start_msk.strftime('%d.%m.%Y')} — {end_msk.strftime('%d.%m.%Y')}"
        ),
        "rows": rows,
        "total_count": len(logs),
        "filters_student": student_filter,
        "filters_group": group_filter,
        "filters_school": school_filter,
        "filters_date_from": date_from,
        "filters_date_to": date_to,
    }
    return TemplateResponse(request, "admin/ai/daily_report.html", context)


def _model_filter_q(model: str):
    """Q для фильтра «Модель»: матчим и ключ, и отображаемый title.

    В журнале успешные записи исторически хранят title модели, а ошибочные —
    ключ (``User_<pk>``/реестровый id). Фильтр по одному значению раньше
    находил только половину строк; для личных моделей ключ и title вообще
    не совпадали. Один запрос за title — только для выбранного значения.
    """
    query = Q(model_names__contains=[model])
    title = None
    if model.startswith("User_") and model[5:].isdigit():
        title = (
            AIUserModel.objects.filter(pk=int(model[5:]))
            .values_list("title", flat=True)
            .first()
        )
    else:
        info = get_runtime_model_handlers().get(model)
        if info:
            title = info.get("title")
    if title and title != model:
        query |= Q(model_names__contains=[title])
    return query


def admin_request_logs_view(request):
    # 1. 
    if not can_access_logs(request):
        return HttpResponseForbidden("Access denied")


    # 2. 
    qs = _scope_logs_qs(AIRequestLog.objects.all(), request.user)

    mode   = request.GET.get("mode", "").strip()
    model  = request.GET.get("model", "").strip()
    user_q = request.GET.get("user", "").strip()
    date_from = _parse_date(request.GET.get("date_from", ""))
    date_to   = _parse_date(request.GET.get("date_to", ""))

    mode_values = dict(AIRequestLog.MODE_CHOICES)

    if mode in mode_values:
        qs = qs.filter(mode=mode)
    if model:
        qs = qs.filter(_model_filter_q(model))
    if user_q:
        # Универсальный поиск: id (DL-id/логин) и ФИО в любом порядке.
        user_filter = flat_user_q(
            ("external_user_id", "username", "user_full_name"), user_q,
        )
        if user_filter is not None:
            qs = qs.filter(user_filter)
    # Период «от и до» (МСК) — диапазон по sent_at (индекс-хостильно).
    qs = _apply_date_range(qs, date_from, date_to)
    # Группа / школа: поиск по части названия, несколько значений через запятую.
    org_raw = (request.GET.get("org") or "").strip()
    org_terms = [t.strip() for t in org_raw.split(",") if t.strip()]
    if org_terms:
        org_q = Q()
        for term in org_terms:
            org_q |= Q(education_group_name__icontains=term) | Q(education_school_name__icontains=term)
        org_accounts = ExternalDLAccount.objects.filter(org_q).values_list(
            "external_user_id", flat=True
        )
        qs = qs.filter(external_user_id__in=list(org_accounts))
    # response_text в таблицу не вшивается (ленивая подгрузка detail-json по
    # раскрытию строки, см. request_logs_table.html) — с страницы его не читаем,
    # так что не таскаем из БД: он был самой тяжёлой частью AJAX-обновления
    # (десятки МБ на страницу и почти мгновенная динамика не получалась).
    # message НЕ defer: _is_batch_solve_log парсит «Batch solve run <hex>».
    qs = qs.order_by("-sent_at").defer("response_text")

    paginator = Paginator(qs, 50)
    page_number = request.GET.get("page")
    page_obj = paginator.get_page(page_number)

    # ОДНА таблица на странице: обычные запросы и пакетные прогоны в одном
    # списке (ТЗ: «в журнале запросов ВСЁ должно быть в одной таблице»).
    # Порядок — свежие сверху (qs отсортирован по -sent_at).
    batch_contexts = _batch_log_row_contexts(page_obj.object_list, user=request.user)
    # Строка таблицы — словарь: {log, batch, row, is_batch}. Шаблон берёт
    # «row» для краткой строки, «log» — для развёртки деталей.
    rows = build_journal_rows(
        request, page_obj.object_list, batch_contexts=batch_contexts,
    )

    # Build the query string carried by pagination links. ``urlencode`` over a
    # QueryDict *without* doseq stringifies each value-list (``str(['x'])`` =
    # "['x']"), which is how the pagination URL used to carry ``date_from=['']``
    # and 500 page 2. Build a plain dict of non-empty, non-garbage values and
    # urlencode with doseq=True so list values expand to real parameters.
    cleaned = {}
    for key in request.GET:
        if key == "page":
            continue
        for val in request.GET.getlist(key):
            val = (val or "").strip()
            if not val:
                continue
            # Drop leftover stringified-list garbage ("['']", "['x']") from
            # stale bookmarks/links; doseq above stops us from generating it.
            if val.startswith("[") and val.endswith("]"):
                continue
            cleaned.setdefault(key, []).append(val)
    filters_query_str = urlencode(cleaned, doseq=True)
    if filters_query_str:
        filters_query_str += "&"

    # Контекст. XHR-замена таблицы (динамические фильтры) рендерит ТОЛЬКО
    # партиал request_logs_table.html — ему нужны page_obj/rows/filters_query/
    # moscow_tz; each_context + choices + filters он не читает (статика JS
    # переживает replaceWith), а собирать их на каждый keystroke дорого.
    is_xhr = request.headers.get("X-Requested-With") == "XMLHttpRequest"

    context = {
        "page_obj": page_obj,
        # Строки журнала (обычные запросы И пакетные прогоны — одна таблица).
        "rows": rows,
        "filters_query": filters_query_str,
        "moscow_tz": MOSCOW_TZ,
    }

    if is_xhr:
        template = "admin/ai/request_logs_table.html"
    else:
        # Build model choices from runtime handlers (all registered models).
        _handlers = get_runtime_model_handlers()
        model_choices = [
            {"key": key, "title": info["title"]}
            for key, info in _handlers.items()
        ]
        # Личные модели не входят в глобальный реестр, но их запросы есть в
        # журнале — фильтр должен их находить (включая уже выключенные).
        model_choices.extend(user_model_filter_choices())
        context.update({
            **ai_admin_site.each_context(request),
            "title": "DL.AI: Логи запросов",
            # Кнопки паузы/перезапуска в развёртке строк — тем же правам, что /arm/solve/.
            "arm_actions": can_access_arm(request),
            "mode_choices": AIRequestLog.MODE_CHOICES,
            "model_choices": model_choices,
            "own_logs_only": logs_scope_is_own_user(request.user),
            "filters": {
                "mode": mode,
                "model": model,
                "user": user_q,
                "org": org_raw,
                "date_from": date_from,
                "date_to": date_to,
            },
        })
        template = "admin/ai/request_logs.html"

    return TemplateResponse(request, template, context)


def _is_batch_solve_log(log):
    """True для записей batch-solve ARM-прогона (старых mode=solve+sentinel,
    новых mode=batch_solve и mode=prompt_debug — «Отладка промтов» рисуется
    той же мини-таблицей результатов). У таких логов вместо текста запроса в
    деталях рисуется мини-таблица результатов из /arm/solve/."""
    return (
        log.source == "arm"
        and log.mode in ("batch_solve", "solve", "prompt_debug")
        # "Batch solve run <hex>" и "Batch solve rerun <hex>" — оба ведут в
        # таблицу результатов (см. _BATCH_RUN_ID_RE).
        and _batch_run_id_from_log(log) is not None
    )


def _build_batch_log_snapshot(log):
    """Собрать snapshot {run_id, course_id, file_extension, node_ids, results,
    report, run_status, run_name} для детали batch-solve лога — тот же формат,
    что потребляет JS мини-таблицы в /arm/solve/. Возвращает None, если
    прогон/результаты не найдены (тогда детал отрисуется как обычный
    текстовый лог)."""
    from ai.runners.arm_runner import (
        _attach_log_lines,
        _batch_results_from_db,
        _build_batch_report,
    )

    run_id_hex = _batch_run_id_from_log(log)
    if not run_id_hex:
        return None
    try:
        test_run = AIModelTestRun.objects.get(run_id=run_id_hex)
    except AIModelTestRun.DoesNotExist:
        return None

    # Лёгкие результаты (lazy_body): деталь журнала не встраивает мегабайты
    # текста в HTML — тело результата подтягивается по AJAX при раскрытии
    # строки (тот же эндпоинт, что у /arm/solve/).
    results = _batch_results_from_db(test_run, light=True)
    report = _build_batch_report(
        results,
        run_topic_id=test_run.topic_id,
        run_topic_name=test_run.topic_name,
    )
    # Журнал прогона (сбои модели и повторы) — из сохранённого отчёта.
    report = _attach_log_lines(report, (test_run.report or {}).get("log_lines"))
    # Карточка «Прогон» (время) — та же, что на /arm/solve/.
    from ai.runners.arm_runner import _attach_run_meta
    # Прогон на паузе ТОЖЕ не завершён — цифры промежуточные (живой поллинг
    # на фронте стартует и для paused). Раньше пауза считалась «финалом»:
    # плашки «цифры промежуточные» не было, хотя прогон не закончился.
    run_in_progress = test_run.status in (
        AIModelTestRun.STATUS_RUNNING, AIModelTestRun.STATUS_PAUSED,
    )
    _attach_run_meta(
        report,
        test_run.started_at.timestamp() if test_run.started_at else None,
        test_run.finished_at.timestamp() if test_run.finished_at else None,
        now_ts=time.time() if run_in_progress else None,
    )
    if run_in_progress and report is not None:
        # Отчёт построен по текущим строкам БД прогона — цифры промежуточные:
        # та же плашка честности, что у живого снапшота (arm_runner.
        # _interim_live_report); финал придёт без флага.
        report["interim"] = True

    # file_extension — первый непустой снимок из результатов.
    file_extension = ""
    node_ids = []
    seen_nodes = set()
    for r in results:
        ext = r.get("file_extension") or ""
        if ext and not file_extension:
            file_extension = ext
        nid = r.get("task_node_id")
        if nid and nid not in seen_nodes:
            seen_nodes.add(nid)
            node_ids.append(nid)

    # Развёртка журнала: ВСЕ задачи прогона (решённые и нерешённые) с
    # пометками по моделям + фактически использованные промпты (distinct
    # по снимкам пар; легаси-строки без снимка не попадают).
    task_names = {}
    models_by_node = {}
    prompts_map = {}
    for r in results:
        nid = r.get("task_node_id")
        if not nid:
            continue
        if nid not in task_names:
            task_names[nid] = r.get("task_name") or ""
        info = models_by_node.setdefault(nid, {})
        model_title = r.get("model_title") or r.get("model_key") or "—"
        info[model_title] = (r.get("verdict") == "solved")
        pid = r.get("prompt_id")
        pname = (r.get("prompt_name") or "").strip()
        if pid and pname:
            prompts_map.setdefault(pid, pname)
    tasks = []
    for nid in node_ids:
        info = models_by_node.get(nid, {})
        tasks.append({
            "node_id": nid,
            "name": task_names.get(nid, ""),
            "solved": any(info.values()),
            "solved_models": sorted(m for m, ok in info.items() if ok),
            "total_models": sorted(info),
            "dl_url": dl_task_url(nid, test_run.course_id),
        })

    return {
        "run_id": run_id_hex,
        # batch | prompt_debug — деталь журнала по-разному подписывает прогон
        # и скрывает «Повторить прогон» у отладки промтов.
        "run_type": test_run.run_type,
        "course_id": test_run.course_id,
        "file_extension": file_extension,
        "node_ids": node_ids,
        "results": results,
        "report": report,
        # Статус прогона и ручное название — для шапки деталей журнала.
        "run_status": test_run.status,
        "run_name": run_name_for(test_run),
        # Пар (строк результата) завершено на текущий момент — для честной
        # пометки в XLSX выполняющегося прогона.
        "run_completed_pairs": len(results),
        # Полный список задач с отметками решённости по моделям.
        "tasks": tasks,
        "prompts": [{"id": pid, "name": name} for pid, name in prompts_map.items()],
    }


def _batch_log_row_contexts(logs, user=None):
    """Bulk-контекст batch-строк для страницы списка журнала.

    Для каждой batch-solve записи страницы (одним запросом AIModelTestRun и
    одним запросом AIModelTestResult с select_related('task')) собирает
    {log.pk: {run_id, course_id, file_extension, tasks: [{node_id, name}],
    run_status_display, run_name, pinned}}.
    В tasks попадают только НЕрешённые задачи прогона (ни одна модель не дала
    solved) — решённые в списке журнала не показываются.
    Отличие от _build_batch_log_snapshot: НЕ тянет raw_response/results —
    списку нужен только курс/задачи, без N+1 по 50 строкам.

    ``user`` — для флага ``pinned`` (закреплён ли прогон этим пользователем,
    ★ кнопка закрепления в списке журнала); None — флаг не проставляется.
    """
    from ..models import AIModelTestResult

    run_ids = {}
    for log in logs:
        if not _is_batch_solve_log(log):
            continue
        run_id = _batch_run_id_from_log(log)
        if run_id:
            run_ids[log.pk] = run_id
    if not run_ids:
        return {}

    # Закрепления пользователя — одним запросом (★ в строках журнала).
    pinned_log_pks = set()
    if user is not None and getattr(user, "is_authenticated", False):
        pinned_log_pks = set(
            AIPinnedBatchRun.objects.filter(
                user=user, log_id__in=set(run_ids)
            ).values_list("log_id", flat=True)
        )

    contexts = {}
    # Прогоны — точечной выборкой: нужны только поля, которые читаются ниже
    # (статус, курс, название, время старта/финиша, параметры запуска).
    # Полная загрузка тянула бы message/error_message (TextField) впустую.
    # Набор полей совпадает с тем, что читают run_name_for/run_finish_meta.
    runs = {
        r.run_id: r
        for r in AIModelTestRun.objects.filter(
            run_id__in=set(run_ids.values())
        ).only(
            "run_id", "course_id", "status", "run_name", "run_params",
            "run_type", "started_at", "finished_at",
        )
    }

    # Задачи и расширение — по прогону (run_id уникален), затем раскладываем
    # по строкам журнала: одна запись журнала = один прогон. Решённые задачи
    # (задача×модель с verdict='solved' есть хотя бы для одной модели) в превью
    # не показываем — интерес представляют только нерешённые; полный список с
    # пометками моделей уходит в развёртку (ленивый AJAX снапшота). Заодно
    # собираем снимки промптов (distinct по prompt_id — сколько использовано,
    # столько и показываем; легаси-пустые снимки не попадают).
    tasks_by_run = {}
    seen_nodes_by_run = {}
    solved_nodes_by_run = {}
    models_by_run = {}
    prompts_by_run = {}
    ext_by_run = {}
    for r in (
        AIModelTestResult.objects
        .filter(run__run_id__in=set(run_ids.values()))
        .values(
            "run__run_id",
            "file_extension_snapshot",
            "verdict",
            "model_title",
            "model_key",
            "prompt_id",
            "prompt_name",
            "task__node_id",
            "task__name",
        )
        .order_by("id")
    ):
        # r["run__run_id"] — строковый идентификатор прогона (тот же, что
        # в AIModelTestRun.run_id). Тяжёлые поля (raw_response/code/
        # dl_comment) НЕ тянутся: списку журнала нужны только перечисленные
        # колонки — на странице 50 прогонов это десятки мегабайт лишнего.
        run_key = r["run__run_id"]
        ext = r["file_extension_snapshot"] or ""
        if ext and run_key not in ext_by_run:
            ext_by_run[run_key] = ext
        node_id = r["task__node_id"]
        if node_id:
            is_solved = r["verdict"] == "solved"
            if is_solved:
                solved_nodes_by_run.setdefault(run_key, set()).add(node_id)
            bucket = tasks_by_run.setdefault(run_key, [])
            # Множество node_id по прогону — вместо any() по списку (был O(n²)
            # на числе пар прогона).
            seen_nodes = seen_nodes_by_run.setdefault(run_key, set())
            if node_id not in seen_nodes:
                seen_nodes.add(node_id)
                bucket.append({
                    "node_id": node_id,
                    "name": r["task__name"] or "",
                })
            # Пометки по моделям: модель → решено ли, для развёртки списка задач.
            per_node = models_by_run.setdefault(run_key, {}).setdefault(node_id, {})
            model_title = r["model_title"] or r["model_key"] or ""
            if model_title and model_title not in per_node:
                per_node[model_title] = is_solved
        if r["prompt_id"] and r["prompt_name"]:
            run_prompts = prompts_by_run.setdefault(run_key, {})
            if r["prompt_id"] not in run_prompts:
                run_prompts[r["prompt_id"]] = r["prompt_name"]

    for log_pk, run_id in run_ids.items():
        run_obj = runs.get(run_id)
        if run_obj is None:
            continue
        solved_nodes = solved_nodes_by_run.get(run_id, set())
        all_tasks = tasks_by_run.get(run_id, [])
        tasks = [t for t in all_tasks if t["node_id"] not in solved_nodes]
        per_node_models = models_by_run.get(run_id, {})
        tasks_all = [
            {
                "node_id": t["node_id"],
                "name": t["name"],
                "solved": t["node_id"] in solved_nodes,
                "solved_models": sorted(m for m, ok in per_node_models.get(t["node_id"], {}).items() if ok),
                "total_models": sorted(per_node_models.get(t["node_id"], {})),
                "dl_url": dl_task_url(t["node_id"], run_obj.course_id),
            }
            for t in all_tasks
        ]
        contexts[log_pk] = {
            # Полный список задач (решённые + нерешённые) и счётчики —
            # для заголовка/показа всех задач в развёртке строки журнала.
            "tasks_all": tasks_all,
            "tasks_total": len(all_tasks),
            "tasks_solved_count": len(all_tasks) - len(tasks),
            "tasks_unsolved_count": len(tasks),
            "prompts": [
                {"id": pid, "name": name}
                for pid, name in prompts_by_run.get(run_id, {}).items()
            ],
            "run_id": run_id,
            # batch | prompt_debug: строка журнала помечается режимом и не
            # предлагает «Повторить прогон» для отладки промтов.
            "run_type": run_obj.run_type,
            "course_id": run_obj.course_id,
            "file_extension": ext_by_run.get(run_id, ""),
            "tasks": tasks,
            # Статус прогона (Выполнен/Прерван) и ручное название —
            # отображаются в строке журнала вместо статуса записи.
            "run_status": run_obj.status,
            "run_status_display": batch_run_status_display(run_obj.status),
            "run_name": run_name_for(run_obj),
            # Время окончания и общее время завершённого прогона (инлайн-блок
            # «Прогон» в развёртке строки; не завершён → пустые строки → «—»).
            **run_finish_meta(run_obj),
            # Свёрнутые строки для ячейки таблицы (первые 3 + «+N ещё»)
            # и полный список для title-подсказки.
            "tasks_preview": _tasks_preview(tasks),
            "tasks_title": "; ".join(f"{t['name']} ({t['node_id']})" for t in tasks),
            # Закреплён ли прогон этим пользователем (★ кнопка закрепления).
            "pinned": log_pk in pinned_log_pks,
            "pin_url": f"/ai/admin/ai/request_logs/{log_pk}/pin/",
        }
    return contexts


def _tasks_preview(tasks, limit=3):
    """«Задача (id), Задача (id), Задача (id) +N ещё» — для ячейки списка."""
    if not tasks:
        return "—"
    parts = [f"{t['name']} ({t['node_id']})" for t in tasks[:limit]]
    if len(tasks) > limit:
        parts.append(f"+{len(tasks) - limit} ещё")
    return ", ".join(parts)


def _arm_results_xlsx_response(results, run_id, note=None):
    """Общий HTTP-ответ с .xlsx-матрицей задача×модель (см. export.py)."""
    from .export import XLSX_CONTENT_TYPE, build_arm_results_xlsx

    payload = build_arm_results_xlsx(results, note=note)
    response = HttpResponse(
        payload, content_type=XLSX_CONTENT_TYPE,
    )
    response["Content-Disposition"] = (
        f'attachment; filename="arm_solve_results_{run_id}.xlsx"'
    )
    return response


def admin_request_log_xlsx_view(request, log_id):
    """XLSX-выгрузка результатов batch-solve прогона из записи журнала.

    Тот же файл, что даёт кнопка «Скачать результаты» на /arm/solve/:
    матрица задача×модель (см. export.build_arm_results_xlsx).
    """
    if not can_access_logs(request):
        return HttpResponseForbidden("Access denied")

    log, error = _get_scoped_log(request, log_id)
    if error is not None:
        return error
    if not _is_batch_solve_log(log):
        return JsonResponse({"error": "Выгрузка доступна только для записей пакетного решения"}, status=404)

    snapshot = _build_batch_log_snapshot(log)
    if snapshot is None:
        return JsonResponse({"error": "Прогон ARM не найден в БД"}, status=404)
    if not snapshot["results"]:
        return JsonResponse({"error": "В прогоне нет результатов"}, status=404)

    # Прогон ещё идёт — в файле только завершённые к этому моменту пары
    # (та же честная пометка, что у прямого скачивания с /arm/solve/).
    note = None
    if snapshot["run_status"] in (
        AIModelTestRun.STATUS_RUNNING, AIModelTestRun.STATUS_PAUSED,
    ):
        note = (
            "ВНИМАНИЕ: работа ещё выполняется — в файле пары, завершённые"
            f" на момент скачивания ({snapshot['run_completed_pairs']})."
        )
    return _arm_results_xlsx_response(snapshot["results"], snapshot["run_id"], note=note)


def admin_request_log_detail_view(request, log_id):
    if not can_access_logs(request):
        return HttpResponseForbidden("Access denied")

    log, error = _get_scoped_log(request, log_id, json_errors=False)
    if error is not None:
        return error

    context = {
        **ai_admin_site.each_context(request),
        "title": "DL.AI: Детали запроса",
        "log": log,
        "model_display": format_model_names(log.model_names),
        "moscow_tz": MOSCOW_TZ,
        # Кнопки паузы/перезапуска прогона в детали журнала.
        "arm_actions": can_access_arm(request),
        "is_batch_log": False,
        "batch_snapshot": None,
    }

    if _is_batch_solve_log(log):
        snapshot = _build_batch_log_snapshot(log)
        if snapshot is not None:
            context["is_batch_log"] = True
            context["batch_snapshot"] = snapshot

    return TemplateResponse(request, "admin/ai/request_logs_detail.html", context)


@require_POST
def resend_request_view(request, log_id):
    """Повторная отправка запроса к AI-модели из записи лога.

    Берёт message, model_key из лога и отправляет на модель через
    async_to_sync(handler)(message, client_id). Создаёт новую запись лога.
    """
    from asgiref.sync import async_to_sync
    from django.utils import timezone

    if not can_access_logs(request):
        return JsonResponse({"error": "Access denied"}, status=403)

    # Мутация: чужой (даже закреплённый) лог resend'ить нельзя.
    log, error = _get_scoped_log(request, log_id, allow_pinned=False)
    if error is not None:
        return error

    # ARM batch-solve logs have message="Batch solve run|rerun <run_id>" and must be
    # rerun as a full batch (same models, tasks, prompt, language) under the
    # caller's own DLSID — a plain resend to one model would be meaningless.
    # Старые batch-логи использовали mode="solve" + sentinel; новые —
    # mode="batch_solve". Принимаем оба.
    if _is_batch_solve_log(log):
        return _rerun_arm_batch(request, log)

    # Resolve the model handler.
    handlers = get_runtime_model_handlers()
    model_names = log.model_names or []
    if not model_names:
        return JsonResponse({"error": "В логе не указана модель"}, status=400)

    # Try to find a matching handler by model name (could be key or title).
    model_key = None
    for name in model_names:
        if name in handlers:
            model_key = name
            break
    if model_key is None:
        # Try matching by title.
        for key, info in handlers.items():
            if info["title"] in model_names:
                model_key = key
                break
    if model_key is None:
        return JsonResponse(
            {"error": f"Модель '{model_names[0]}' недоступна. Доступные: {', '.join(handlers.keys())}"},
            status=400,
        )

    handler_info = handlers[model_key]
    handler = handler_info["handler"]
    model_title = handler_info["title"]

    message = log.message or ""
    if not message.strip():
        return JsonResponse({"error": "В логе пустое сообщение"}, status=400)

    client_id = f"resend-{log.pk}-{model_key}"

    start_time = timezone.now()
    new_log = AIRequestLog.objects.create(
        user=log.user,
        username=log.username,
        external_user_id=log.external_user_id,
        user_full_name=log.user_full_name,
        client_id=client_id,
        source=log.source,
        mode=log.mode,
        sent_at=start_time,
        model_names=[model_title],
        message=message,
        programming_language_id=log.programming_language_id,
        programming_language_name=log.programming_language_name,
        topic_id=log.topic_id,
        topic_name=log.topic_name,
        prompt_id=log.prompt_id,
        prompt_name=log.prompt_name,
        task_node_id=log.task_node_id,
        task_name=log.task_name,
    )

    try:
        response = async_to_sync(handler)(message, client_id)
        end_time = timezone.now()

        if isinstance(response, tuple):
            response_text = str(response[0] or "") if len(response) > 0 else ""
            tokens = response[1] if len(response) > 1 else 0
            # 5-й элемент кортежа — токены промпта (учёт prompt+completion).
            prompt_tokens = response[4] if len(response) > 4 else 0
        else:
            response_text = str(response or "")
            tokens = 0
            prompt_tokens = 0

        response_text = response_text[:5000]

        if not response_text.strip():
            new_log.received_at = end_time
            new_log.duration_seconds = (end_time - start_time).total_seconds()
            new_log.response_text = response_text
            new_log.tokens = tokens or 0
            new_log.tokens_prompt = prompt_tokens or 0
            new_log.status = AIRequestLog.STATUS_ERROR
            new_log.error_message = "Модель вернула пустой ответ"
            new_log.save()
            return JsonResponse({
                "success": False,
                "error": "Модель вернула пустой ответ",
                "new_log_id": new_log.pk,
            })

        new_log.received_at = end_time
        new_log.duration_seconds = (end_time - start_time).total_seconds()
        new_log.response_text = response_text
        new_log.tokens = tokens or 0
        new_log.tokens_prompt = prompt_tokens or 0
        new_log.status = AIRequestLog.STATUS_SUCCESS
        new_log.save()

        return JsonResponse({
            "success": True,
            "new_log_id": new_log.pk,
            "response_preview": response_text[:200],
        })
    except Exception as exc:
        end_time = timezone.now()
        new_log.received_at = end_time
        new_log.duration_seconds = (end_time - start_time).total_seconds()
        new_log.status = AIRequestLog.STATUS_ERROR
        new_log.error_message = str(exc)[:2000]
        new_log.save()
        logger.exception("Resend request failed for log %s", log_id)
        return JsonResponse({
            "success": False,
            "error": str(exc)[:500],
            "new_log_id": new_log.pk,
        }, status=500)


def _resolve_dl_session_id(request) -> str:
    """Resolve the caller's DL session id from the session or DLSID cookie.

    Mirrors ``TaskAdmin.refresh_from_dl`` / ``get_task_info_view`` so the logs
    page can fetch a task statement from DL when no local ``Task`` cache exists.
    """
    session_id = (request.session.get("external_session_id") or "").strip()
    if not session_id:
        session_id = resolve_dl_session_id(request)
    return session_id


def admin_request_log_task_text_view(request):
    """Return the text of a task for the in-page «click task → show text» modal.

    GET ``node_id`` (int, required). Prefers the locally cached ``Task.statement``
    (populated by ``TaskAdmin.refresh_from_dl`` / ``ensure_task``); falls back to a
    live DL fetch via ``fetch_task_info`` using the caller's DLSID session. Never
    500s — DL errors map to JSON error responses.
    """
    if not can_access_logs(request):
        return JsonResponse({"ok": False, "error": "Access denied"}, status=403)

    try:
        node_id = int(request.GET.get("node_id", ""))
    except (ValueError, TypeError):
        return JsonResponse(
            {"ok": False, "error": "node_id обязателен и должен быть числом"},
            status=400,
        )

    # 1) Local cache first — fast, no DL dependency.
    task = Task.objects.filter(node_id=node_id).first()
    if task and (task.statement or "").strip():
        return JsonResponse({
            "ok": True,
            "name": task.name or str(node_id),
            "statement": task.statement,
            "source": "cache",
        })

    # 2) DL fallback — live fetch using the caller's session.
    session_id = _resolve_dl_session_id(request)
    if not session_id:
        return JsonResponse(
            {"ok": False, "error": "Нет DLSID — получить условие из DL невозможно"},
            status=503,
        )

    try:
        data = fetch_task_info(node_id, session_id=session_id, remove_html_tags=True)
    except (DLUnauthorizedError, DLForbiddenError, DLTaskNotFoundError,
            DLApiUnavailable, DLServerError) as exc:
        return dl_error_response(exc, extra={"ok": False})

    statement = (data.get("statement") or data.get("currentStatement") or "").strip()

    # DL's own HTML stripping sometimes yields an empty statement for tasks whose
    # condition is visible on the site (DL's stripper fails on the markup). Re-fetch
    # the raw response and strip HTML server-side. Mirrors get_task_info_view.
    if not statement:
        try:
            raw = fetch_task_info(node_id, session_id=session_id, remove_html_tags=None)
            raw_statement = (
                raw.get("statement") or raw.get("currentStatement") or ""
            ).strip()
            if raw_statement:
                statement = strip_tags(raw_statement).strip()
        except DLApiError:
            pass  # keep the original (empty) statement

    name = (data.get("name") or "").strip() or str(node_id)
    if not statement:
        return JsonResponse(
            {"ok": False, "error": "У задачи нет текста условия"},
            status=404,
        )
    return JsonResponse({
        "ok": True,
        "name": name,
        "statement": statement,
        "source": "dl",
    })


def _rerun_arm_batch(request, log):
    """Перезапуск batch-solve ARM-прогона под DLSID текущего пользователя.

    Извлекает run_id из ``log.message`` ("Batch solve run|rerun <uuid>"), находит
    ``AIModelTestRun``, восстанавливает параметры (node_ids, model_keys,
    file_extension, prompt_id, language) из результатов прогона и запускает
    новый batch через ``start_batch_solve_run`` с session_id текущего юзера.
    """
    from ..models import AIModelTestRun, AIModelTestResult, Prompt
    from ai.runners.arm_runner import start_batch_solve_run
    from ..services.task_registry import EXTENSION_TO_LANG, extension_to_language_ids

    if not can_access_logs(request):
        return JsonResponse({"error": "Access denied"}, status=403)

    # 1. Extract run_id from message.
    run_id_hex = _batch_run_id_from_log(log)
    if not run_id_hex:
        return JsonResponse({"error": "Не удалось извлечь run_id из лога"}, status=400)

    try:
        test_run = AIModelTestRun.objects.get(run_id=run_id_hex)
    except AIModelTestRun.DoesNotExist:
        return JsonResponse({"error": "Прогон ARM не найден в БД"}, status=404)

    # 2. Collect node_ids and model_keys from AIModelTestResult rows.
    # ОДИН запрос вместо четырёх (exists + итерация + distinct + first):
    # тяжёлые поля (raw_response/code) не нужны — только task.node_id,
    # model_key и снимок расширения.
    rows = list(
        AIModelTestResult.objects.filter(run=test_run)
        .values("task__node_id", "model_key", "file_extension_snapshot")
    )
    if not rows:
        return JsonResponse({"error": "В прогоне нет результатов — нечего перезапускать"}, status=400)

    node_ids = []
    seen_nodes = set()
    model_keys = []
    seen_models = set()
    for r in rows:
        node_id = r["task__node_id"]
        if node_id and node_id not in seen_nodes:
            seen_nodes.add(node_id)
            node_ids.append(node_id)
        model_key = r["model_key"]
        if model_key and model_key not in seen_models:
            seen_models.add(model_key)
            model_keys.append(model_key)

    if not node_ids:
        return JsonResponse({"error": "Не найдено задач в результатах прогона"}, status=400)
    if not model_keys:
        return JsonResponse({"error": "Не найдено моделей в результатах прогона"}, status=400)

    # 3. File extension from first result snapshot.
    file_extension = ""
    for r in rows:
        snapshot = (r["file_extension_snapshot"] or "").strip()
        if snapshot:
            file_extension = snapshot
            break
    if not file_extension:
        return JsonResponse({"error": "Не найдено расширение файла в результатах прогона"}, status=400)

    # 4. Prompt id from the run (or from the log).
    prompt_id = test_run.prompt_id or log.prompt_id

    # 5. Language name from extension.
    prog_lang_name = EXTENSION_TO_LANG.get(file_extension, "")
    prog_lang_ids = extension_to_language_ids(file_extension) if file_extension else set()
    prog_lang_id = next(iter(prog_lang_ids), None) if prog_lang_ids else None

    # 6. Prompt name + topic from Prompt.
    prompt_name = ""
    topic_id_log = None
    topic_name_log = ""
    if prompt_id:
        try:
            prompt_obj = Prompt.objects.select_related("topic").get(id=int(prompt_id))
            prompt_name = prompt_obj.prompt_name_ru or ""
            if prompt_obj.topic:
                topic_id_log = prompt_obj.topic_id
                topic_name_log = prompt_obj.topic.topic_name_ru or ""
        except (Prompt.DoesNotExist, ValueError):
            pass

    # 7. Session id from the caller (NOT from the original log).
    session_id = _resolve_dl_session_id(request)
    if not session_id:
        return JsonResponse(
            {"error": "Нет DLSID — требуется авторизация на dl.gsu.by."},
            status=400,
        )

    # 8. Launch the new batch.
    new_run_id, start_error = start_batch_solve_run(
        node_ids,
        model_keys,
        request.user.id,
        session_id,
        ui_language="Русский",
        dl_test=True,
        prompt_id=prompt_id,
        course_id=test_run.course_id,
        solve_file_extension=file_extension,
        solve_prog_lang_name=prog_lang_name,
        programming_language_id=prog_lang_id,
        programming_language_name=prog_lang_name,
        prompt_name=prompt_name,
        topic_id=topic_id_log,
        topic_name=topic_name_log,
    )
    if not new_run_id:
        return JsonResponse(
            {"error": start_error or "Не удалось запустить batch solve"},
            status=400,
        )

    from ai.runners.arm_runner import get_arm_run_snapshot
    return JsonResponse({
        "success": True,
        "run_id": new_run_id,
        "run": get_arm_run_snapshot(new_run_id),
        "message": f"Перезапущен: {len(node_ids)} задач × {len(model_keys)} моделей (расширение {file_extension})",
    })


@require_POST
def rerun_arm_batch_view(request, log_id):
    """Public entry point for rerun-arm URL — loads the log and delegates."""
    if not can_access_logs(request):
        return JsonResponse({"error": "Access denied"}, status=403)
    # Мутация: чужой (даже закреплённый) прогон не перезапускаем.
    log, error = _get_scoped_log(request, log_id, allow_pinned=False)
    if error is not None:
        return error
    return _rerun_arm_batch(request, log)
