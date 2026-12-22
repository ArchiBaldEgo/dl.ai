"""Страница «Бэкапы БД» — скачивание резервных копий базы из админки.

В папке ``backups/`` (ротация ``scripts/backup_runner.sh``, до трёх
файлов ``dl_ai_db_YYYYMMDD_HHMMSS.sql.gz``) лежат полные дампы БД. Страница
показывает актуальные версии и отчёт о скачиваниях (кто, когда, какой файл).

Доступ: суперюзер или член встроенной группы «Разработчик»
(``can_access_db_backups``). Каждое скачивание пишется в
``AIDbBackupDownload``; имя файла жёстко валидируется по шаблону и
разрешается внутри папки бэкапов (path-traversal barrier).
"""

from __future__ import annotations

import os
import re
from datetime import datetime, timezone as dt_timezone
from pathlib import Path

from django.conf import settings
from django.core.paginator import Paginator
from django.http import FileResponse, HttpResponseForbidden, HttpResponseNotFound
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_POST

from ai.core.constants import MOSCOW_TZ
from ..models import AIDbBackupDownload
from ..services.user_directory import display_name_for_user, dl_id_for_user
from .permissions import can_access_db_backups
from .site import ai_admin_site

#: Имя файла бэкапа, создаваемого backup_runner.sh. Только такой формат
#: допускается к скачиванию (никаких путей/произвольных имён).
_FILENAME_RE = re.compile(r"^dl_ai_db_(\d{8})_(\d{6})\.sql\.gz$")

#: Сколько версий показываем и разрешаем скачивать (ротация держит 3).
MAX_BACKUPS = 3

#: Строк отчёта на странице.
_REPORT_PAGE_SIZE = 50


def backup_dir() -> Path:
    """Папка с бэкапами (по умолчанию ``<BASE_DIR>/backups``)."""
    raw = os.getenv("DB_BACKUP_DIR") or ""
    if raw:
        return Path(raw)
    return Path(settings.BASE_DIR) / "backups"


def _human_size(size: int) -> str:
    if size >= 1024 * 1024:
        return f"{size / (1024 * 1024):.1f} МБ"
    if size >= 1024:
        return f"{size / 1024:.1f} КБ"
    return f"{size} Б"


def _version_time(filename: str, mtime: float):
    """Время версии: из имени файла (UTC), фолбэк — mtime файла."""
    match = _FILENAME_RE.match(filename)
    if match:
        try:
            parsed = datetime.strptime(
                match.group(1) + match.group(2), "%Y%m%d%H%M%S"
            ).replace(tzinfo=dt_timezone.utc)
            return timezone.localtime(parsed, MOSCOW_TZ)
        except ValueError:
            pass
    return timezone.localtime(
        datetime.fromtimestamp(mtime, tz=dt_timezone.utc), MOSCOW_TZ
    )


def list_backups(limit: int = MAX_BACKUPS) -> list[dict]:
    """Актуальные бэкапы (новые первыми): не больше ``limit`` штук."""
    folder = backup_dir()
    try:
        entries = list(folder.iterdir())
    except OSError:
        return []
    items = []
    for path in entries:
        if not _FILENAME_RE.match(path.name):
            continue
        try:
            if not path.is_file():
                continue
            stat = path.stat()
        except OSError:
            continue
        items.append({
            "name": path.name,
            "size": _human_size(stat.st_size),
            "mtime": stat.st_mtime,
            "version_time": _version_time(path.name, stat.st_mtime).strftime(
                "%d.%m.%Y %H:%M:%S"
            ),
        })
    items.sort(key=lambda item: item["mtime"], reverse=True)
    return items[:limit]


def _resolve_backup_path(filename: str) -> Path | None:
    """Абсолютный путь к существующему бэкапу внутри папки (или None)."""
    if not _FILENAME_RE.match(filename or ""):
        return None
    base = backup_dir().resolve()
    candidate = (base / filename).resolve()
    if candidate.parent != base:
        return None
    if not candidate.is_file():
        return None
    return candidate


@ai_admin_site.admin_view
def admin_db_backups_view(request):
    """Страница «Бэкапы БД»: список версий + отчёт о скачиваниях."""
    if not can_access_db_backups(request):
        return HttpResponseForbidden("Access denied")

    paginator = Paginator(
        AIDbBackupDownload.objects.select_related("user").all(),
        _REPORT_PAGE_SIZE,
    )
    page_obj = paginator.get_page(request.GET.get("page", 1))
    rows = [
        {
            "when": timezone.localtime(
                entry.downloaded_at, MOSCOW_TZ
            ).strftime("%d.%m.%Y %H:%M:%S"),
            "who": (
                entry.user_full_name
                or entry.username
                or entry.external_user_id
                or "—"
            ),
            "dl_id": entry.external_user_id,
            "username": entry.username,
            "filename": entry.filename,
        }
        for entry in page_obj.object_list
    ]
    context = {
        **ai_admin_site.each_context(request),
        "title": "Бэкапы БД",
        "opts": None,
        "backups": list_backups(),
        "rows": rows,
        "page_obj": page_obj,
        "total_count": paginator.count,
    }
    return render(request, "admin/ai/db_backups.html", context)


@ai_admin_site.admin_view
@require_POST
def admin_db_backup_download_view(request, filename):
    """Скачать версию бэкапа (POST с CSRF) и записать отчёт."""
    if not can_access_db_backups(request):
        return HttpResponseForbidden("Access denied")

    # Скачивать можно только файлы из текущей выдачи страницы (топ-3).
    allowed = {item["name"] for item in list_backups()}
    if filename not in allowed:
        return HttpResponseNotFound("Бэкап не найден")
    path = _resolve_backup_path(filename)
    if path is None:
        return HttpResponseNotFound("Бэкап не найден")

    try:
        file_handle = open(path, "rb")
    except OSError:
        return HttpResponseNotFound("Бэкап не найден")

    user = request.user
    AIDbBackupDownload.objects.create(
        user=user,
        external_user_id=dl_id_for_user(user),
        username=user.get_username() or "",
        user_full_name=display_name_for_user(user),
        filename=filename,
    )
    return FileResponse(
        file_handle,
        as_attachment=True,
        filename=filename,
        content_type="application/gzip",
    )
