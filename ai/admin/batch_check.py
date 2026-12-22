"""Загрузка пакетов, дерево результатов и протокол проверок."""

from itertools import groupby
from pathlib import PurePosixPath
from uuid import uuid4

from django import forms
from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Avg, Count, FloatField, Prefetch, Q, Sum
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast
from django.http import HttpResponseForbidden, HttpResponseNotFound, JsonResponse
from django.shortcuts import redirect
from django.template.response import TemplateResponse
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from ai.core.check_ai_results import BATCH_CHECK_TIMEOUT_SECONDS, SUSPICIOUS_AI_PERCENT
from ..models import AICheckBatch, AICheckBatchFile
from ..services.pangram_client import PangramError, get_balance
from ..services.check_ai_archive import (
    ARCHIVE_MAX_FILES, ARCHIVE_MAX_UNPACKED_BYTES, IGNORED_FOLDERS, PROGRAM_EXTENSIONS,
    ArchiveReaderUnavailable, InvalidCheckArchive, read_archive, is_program as _is_program,
)
from .check_ai import CheckAiForm, SHORT_INPUT_WORDS, check_name_field
from .permissions import can_access_check_ai, is_superuser_user
from .site import ai_admin_site

def _pangram_balance():
    """Баланс ключа Pangram с коротким кэшем: точный, но без лишних запросов."""
    cached = cache.get("check-ai-pangram-balance")
    if cached is not None:
        return cached
    try:
        value = {"available": get_balance()}
    except PangramError as exc:
        value = {"error": str(exc)}
    cache.set("check-ai-pangram-balance", value, 60)
    return value


MAX_BATCH_FILES = ARCHIVE_MAX_FILES
MAX_BATCH_MIB = ARCHIVE_MAX_UNPACKED_BYTES // (1024 * 1024)
Status = AICheckBatchFile.Status


class BatchCheckFileForm(CheckAiForm):
    max_input_mib = 5


class BatchCheckForm(forms.Form):
    name = check_name_field()
    submission_id = forms.UUIDField(
        required=False,
        widget=forms.HiddenInput,
        error_messages={"invalid": "Форма устарела. Откройте новую пакетную проверку."},
    )
    skipped_files = forms.IntegerField(
        required=False,
        min_value=0,
        max_value=2_147_483_647 - MAX_BATCH_FILES,
    )


def _batch_created_response(batch):
    detail_url = reverse("ai_check_ai_batch_detail", args=[batch.pk])
    return JsonResponse({"url": detail_url}, status=201)


def _checks_for(user):
    if is_superuser_user(user):
        return AICheckBatch.objects.all()
    return AICheckBatch.objects.filter(created_by=user)


def _display_files(files):
    return files.defer("source_text").annotate(source_available=~Q(source_text=""))


def _suspicious_files():
    return AICheckBatchFile.objects.alias(
        human_percent=Cast(KeyTextTransform("human_percent", "result"), FloatField()),
    ).filter(
        status=Status.DONE,
    ).filter(
        Q(result__similar_confirmed=True)
        | (
            (Q(result__short_input=False) | Q(result__short_input__isnull=True))
            & Q(human_percent__range=(0, 100 - SUSPICIOUS_AI_PERCENT))
        )
    )


def invalid_batch_file(path, error):
    return AICheckBatchFile(
        relative_path=path, status=Status.ERROR, checked_at=timezone.now(), error=error,
    )


def prepare_batch_file(path, upload):
    form = BatchCheckFileForm(data={}, files={"file": upload})
    if not form.is_valid():
        return invalid_batch_file(path, next(iter(form.errors.values()))[0])
    text = form.cleaned_data["text"]
    return AICheckBatchFile(
        relative_path=path, source_text=text,
        result={"short_input": len(text.split()) < SHORT_INPUT_WORDS},
    )


def save_batch(items, *, user, name, skipped, submission_id=None, api_id=None):
    fields = {
        "created_by": user,
        "checker_name": (user.get_full_name() or user.get_username()) if user is not None else "DL",
        "skipped_count": skipped,
        "name": name,
    }
    # Очередь увидит пакет только после записи всех его файлов.
    with transaction.atomic():
        if api_id:
            batch, created = AICheckBatch.objects.get_or_create(api_id=api_id, defaults=fields)
        elif submission_id:
            batch, created = AICheckBatch.objects.get_or_create(
                created_by=user, submission_id=submission_id, defaults=fields,
            )
        else:
            batch, created = AICheckBatch.objects.create(**fields), True
        if created:
            for item in items:
                item.batch_id = batch.pk
            AICheckBatchFile.objects.bulk_create(items, batch_size=20)
    return batch


def _submit_batch(request):
    batch_form = BatchCheckForm(request.POST)
    if not batch_form.is_valid():
        if batch_form.errors.get("skipped_files"):
            return JsonResponse({"error": "Не удалось определить число пропущенных файлов."}, status=400)
        return JsonResponse({"error": next(iter(batch_form.errors.values()))[0]}, status=400)

    submission_id = batch_form.cleaned_data["submission_id"]
    if submission_id:
        existing = AICheckBatch.objects.filter(created_by=request.user, submission_id=submission_id).first()
        if existing:
            return _batch_created_response(existing)

    uploads = request.FILES.getlist("files")
    paths = request.POST.getlist("paths") or [upload.name for upload in uploads]
    if not uploads or len(uploads) != len(paths):
        return JsonResponse({"error": "Выберите папку с исходниками или файлы программ."}, status=400)
    if len(uploads) > MAX_BATCH_FILES:
        return JsonResponse({"error": f"В одном пакете может быть до {MAX_BATCH_FILES} файлов."}, status=400)

    programs = {}
    skipped = batch_form.cleaned_data["skipped_files"] or 0
    for path, upload in zip(paths, uploads):
        if not _is_program(path) or PurePosixPath(path).name != upload.name or path in programs:
            skipped += 1
            continue
        programs[path] = upload
    if not programs:
        return JsonResponse({"error": "В выбранных папках нет поддерживаемых файлов программ."}, status=400)
    if sum(upload.size for upload in programs.values()) > MAX_BATCH_MIB * 1024 * 1024:
        return JsonResponse({"error": f"Общий размер программ в пакете — до {MAX_BATCH_MIB} МиБ."}, status=400)

    items = [prepare_batch_file(path, upload) for path, upload in sorted(programs.items())]
    batch = save_batch(items, user=request.user, name=batch_form.cleaned_data["name"],
                       skipped=skipped, submission_id=submission_id)
    return _batch_created_response(batch)


def batch_items_from_archive(archive):
    """Распаковывает присланную папку-архив и превращает исходники в файлы пакета."""
    items = []
    skipped = 0
    for path, content in read_archive(
        archive, max_files=MAX_BATCH_FILES, max_total_bytes=MAX_BATCH_MIB * 1024 * 1024,
        max_file_bytes=BatchCheckFileForm.max_input_mib * 1024 * 1024, is_program=_is_program,
    ):
        if path.casefold() == "readme.txt":
            skipped += 1
            continue
        if content is None:
            if path.lower().endswith(".prd"):
                message = "Файл проекта HLCCAD (.prd) двоичный. Для Pangram нужен текстовый исходник."
            elif not _is_program(path):
                message = "Формат файла не поддерживается."
            else:
                message = f"Максимальный размер программы — {BatchCheckFileForm.max_input_mib} МиБ."
            item = invalid_batch_file(path, message)
        else:
            item = prepare_batch_file(path, SimpleUploadedFile(path.rsplit("/", 1)[-1], content))
        items.append(item)
    return items, skipped


def _submit_archive(request):
    """Пакетная проверка из одного архива, загруженного через админку."""
    form = BatchCheckForm({"name": request.POST.get("name")})
    if not form.is_valid():
        return _batch_page(request, status=400, archive_error=next(iter(form.errors.values()))[0])
    upload = request.FILES.get("archive")
    if upload is None:
        return _batch_page(request, status=400, archive_error="Выберите архив RAR, ZIP или 7z.")
    if upload.size > MAX_BATCH_MIB * 1024 * 1024:
        return _batch_page(
            request, status=400, archive_error=f"Размер архива ограничен {MAX_BATCH_MIB} МиБ.",
        )
    try:
        items, skipped = batch_items_from_archive(upload)
    except (InvalidCheckArchive, ArchiveReaderUnavailable) as exc:
        return _batch_page(request, status=400, archive_error=str(exc))
    if not items:
        return _batch_page(request, status=400, archive_error="В архиве нет файлов решений.")
    batch = save_batch(items, user=request.user, name=form.cleaned_data["name"], skipped=skipped)
    return redirect(reverse("ai_check_ai_batch_detail", args=[batch.pk]))


def _batch_page(request, status=200, **context):
    return TemplateResponse(request, "admin/ai/check_ai_batch.html", {
        **ai_admin_site.each_context(request),
        "title": "Пакетная проверка ИИ-генерации",
        "check_ai_tab": "batch",
        "batch_form": BatchCheckForm(initial={"submission_id": uuid4()}),
        "recent_batches": _checks_for(request.user).filter(kind=AICheckBatch.Kind.BATCH).order_by("-id")[:10],
        "extensions": ",".join(sorted(PROGRAM_EXTENSIONS)),
        "ignored_folders": ",".join(sorted(IGNORED_FOLDERS)),
        "max_files": MAX_BATCH_FILES,
        "max_batch_mib": MAX_BATCH_MIB,
        "max_file_mib": BatchCheckFileForm.max_input_mib,
        **context,
    }, status=status)


@require_http_methods(["GET", "POST"])
def admin_check_ai_batch_view(request):
    if not can_access_check_ai(request):
        return HttpResponseForbidden("У вас нет доступа к проверке на ИИ.")
    if request.method == "POST":
        if "archive" in request.FILES:
            return _submit_archive(request)
        return _submit_batch(request)
    return _batch_page(request)


def _empty_folder(name="", path=""):
    return {
        "name": name, "path": path, "folders": {}, "files": [], "visible_count": 0,
        "count": 0, "sum": 0, "confirmed_count": 0,
        "duration_count": 0, "duration_sum": 0, "duration_estimated": False,
        "tokens_count": 0, "tokens_sum": 0,
    }


def _legacy_file_durations(items):
    """Оценивает интервалы между соседними успешными проверками в старом пакете."""
    estimates = {}
    previous = None
    for item in sorted(items, key=lambda file: file.pk):
        if (
            item.duration_seconds is None
            and item.status == Status.DONE and item.checked_at is not None
            and previous is not None and previous.pk + 1 == item.pk
            and previous.status == Status.DONE and previous.checked_at is not None
        ):
            interval = (item.checked_at - previous.checked_at).total_seconds()
            if 0 < interval <= BATCH_CHECK_TIMEOUT_SECONDS:
                estimates[item.pk] = interval
        previous = item
    return estimates


def _result_tree(items, *, suspicious_only=False):
    root = _empty_folder()
    estimates = _legacy_file_durations(items)
    for item in items:
        folder = root
        visible = not suspicious_only or item.is_suspicious
        confirmed = item.status == Status.DONE and bool(item.result.get("similar_confirmed"))
        ai_percent = item.result.get("ai_percent") if item.status == Status.DONE else None
        tokens = item.result.get("tokens") if item.status == Status.DONE else None
        item.tokens = tokens
        item.estimated_duration = estimates.get(item.pk)
        duration = item.duration_seconds if item.duration_seconds is not None else item.estimated_duration
        parts = item.relative_path.split("/")
        for index, part in enumerate(parts[:-1]):
            if part not in folder["folders"]:
                folder["folders"][part] = _empty_folder(part, "/".join(parts[:index + 1]))
            folder = folder["folders"][part]
            folder["visible_count"] += visible
            folder["confirmed_count"] += confirmed
            if ai_percent is not None:
                folder["count"] += 1
                folder["sum"] += ai_percent
            if duration is not None:
                folder["duration_count"] += 1
                folder["duration_sum"] += duration
                folder["duration_estimated"] |= item.estimated_duration is not None
            if tokens is not None:
                folder["tokens_count"] += 1
                folder["tokens_sum"] += tokens
        if visible:
            folder["files"].append(item)
    # В шаблон отдаём списки: папка с именем «values» не должна затенить метод dict.values.
    folders = [root]
    for folder in folders:
        folder["folders"] = [child for child in folder["folders"].values() if child["visible_count"]]
        folder["average"] = folder["sum"] / folder["count"] if folder["count"] else None
        folder["duration_average"] = (
            folder["duration_sum"] / folder["duration_count"] if folder["duration_count"] else None
        )
        folders.extend(folder["folders"])
    return root


def _add_protocol_duration_estimates(page):
    legacy_batches = {}
    for check in page:
        if check.kind == AICheckBatch.Kind.SINGLE:
            for item in check.single_files:
                if item.duration_seconds is None and item.status == Status.DONE and item.checked_at is not None:
                    elapsed = (item.checked_at - check.created_at).total_seconds()
                    if elapsed >= 0:
                        item.estimated_duration = elapsed
        elif check.average_duration is None and check.processed_count == check.file_count:
            legacy_batches[check.pk] = check

    items = AICheckBatchFile.objects.filter(batch_id__in=legacy_batches).only(
        "id", "batch_id", "status", "checked_at", "duration_seconds",
    ).order_by("batch_id", "id")
    for batch_id, files in groupby(items.iterator(), key=lambda file: file.batch_id):
        estimates = _legacy_file_durations(files)
        if estimates:
            check = legacy_batches[batch_id]
            check.estimated_total_duration = sum(estimates.values())
            check.estimated_average_duration = check.estimated_total_duration / len(estimates)


@require_GET
def admin_check_ai_batch_detail_view(request, batch_id):
    if not can_access_check_ai(request):
        return HttpResponseForbidden("У вас нет доступа к проверке на ИИ.")
    batch = _checks_for(request.user).filter(pk=batch_id, kind=AICheckBatch.Kind.BATCH).first()
    if batch is None:
        return HttpResponseNotFound("Пакет проверки не найден.")
    items = list(_display_files(batch.files.all()).order_by("relative_path"))
    if request.GET.get("fragment") == "programs":
        suspicious_only = request.GET.get("suspicious") == "1"
        tree = _result_tree(items, suspicious_only=suspicious_only)
        return TemplateResponse(request, "admin/ai/_check_ai_protocol_programs.html", {
            "tree": tree, "suspicious_only": suspicious_only,
        })
    finished = sum(item.checked_at is not None for item in items)
    context = {
        "batch": batch,
        "tree": _result_tree(items),
        "total": len(items),
        "finished": finished,
        "done": finished == len(items),
    }
    if request.GET.get("fragment") == "1":
        return TemplateResponse(request, "admin/ai/_check_ai_batch_results.html", context)
    return _batch_page(request, **context)


@require_GET
def admin_check_ai_source_view(request, file_id):
    if not can_access_check_ai(request):
        return HttpResponseForbidden("У вас нет доступа к проверке на ИИ.")
    # Открыть исходник можно у любой проверки (не только подозрительной):
    # доступ ограничен своими проверками и наличием сохранённого текста.
    item = AICheckBatchFile.objects.filter(
        pk=file_id, batch__in=_checks_for(request.user),
    ).exclude(source_text="").first()
    if item is None:
        return HttpResponseNotFound("Сохранённый исходный код не найден.")
    return TemplateResponse(request, "admin/ai/check_ai_source.html", {
        **ai_admin_site.each_context(request),
        "title": item.filename,
        "item": item,
    })


@require_GET
def admin_check_ai_protocol_view(request, suspicious_only=False):
    if not can_access_check_ai(request):
        return HttpResponseForbidden("У вас нет доступа к проверке на ИИ.")
    score_filter = Q(files__status=Status.DONE)
    if suspicious_only:
        score_filter = Q(files__in=_suspicious_files().values("pk"))
    checks = _checks_for(request.user).annotate(
        file_count=Count("files"),
        processed_count=Count("files__checked_at"),
        average_duration=Avg("files__duration_seconds"),
        total_duration=Sum("files__duration_seconds"),
        average_ai=Avg(
            Cast(KeyTextTransform("ai_percent", "files__result"), FloatField()),
            filter=score_filter,
        ),
        average_human=Avg(
            Cast(KeyTextTransform("human_percent", "files__result"), FloatField()),
            filter=Q(files__status=Status.DONE),
        ),
        confirmed_count=Count("files", filter=Q(files__result__similar_confirmed=True)),
        total_tokens=Sum(
            Cast(KeyTextTransform("tokens", "files__result"), FloatField()),
            filter=Q(files__status=Status.DONE),
        ),
    ).prefetch_related(Prefetch(
        "files",
        queryset=_display_files(AICheckBatchFile.objects.filter(batch__kind=AICheckBatch.Kind.SINGLE)),
        to_attr="single_files",
    )).order_by("-created_at", "-id")
    # Поиск в протоколе по номеру задания (task_id/qid) и общему тексту.
    task_query = (
        request.GET.get("task_id") or request.GET.get("task")
        or request.GET.get("qid") or request.GET.get("number")
    )
    text_query = request.GET.get("q") or request.GET.get("search") or request.GET.get("query")
    if task_query:
        task_query = str(task_query).strip()
        if task_query:
            checks = checks.filter(
                Q(name__icontains=task_query)
                | Q(files__relative_path__contains=f"qid={task_query}")
                | Q(files__relative_path__icontains=task_query)
            ).distinct()
    if text_query:
        text_query = str(text_query).strip()
        if text_query:
            checks = checks.filter(
                Q(name__icontains=text_query)
                | Q(checker_name__icontains=text_query)
                | Q(files__relative_path__icontains=text_query)
            ).distinct()
    if suspicious_only:
        checks = checks.annotate(suspicious_count=Count("files", filter=score_filter)).filter(suspicious_count__gt=0)
    page = Paginator(checks, 50).get_page(request.GET.get("page"))
    _add_protocol_duration_estimates(page)
    return TemplateResponse(request, "admin/ai/check_ai_protocol.html", {
        **ai_admin_site.each_context(request),
        "title": "Подозрительные программы" if suspicious_only else "Протокол проверки на ИИ",
        "check_ai_tab": "suspicious" if suspicious_only else "protocol",
        "suspicious_only": suspicious_only,
        "page_obj": page,
        "pangram_balance": _pangram_balance(),
    })
