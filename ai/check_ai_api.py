"""API проверки решений для серверной интеграции с DL."""

import json
import re
from collections import Counter
from functools import wraps
from io import BytesIO
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from django.conf import settings
from django.core.exceptions import RequestDataTooBig, TooManyFieldsSent, TooManyFilesSent
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import Count, Q
from django.http import FileResponse, JsonResponse
from django.http.multipartparser import MultiPartParserError
from django.urls import reverse
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST, require_safe

from .admin.batch_check import (
    MAX_BATCH_FILES, MAX_BATCH_MIB, BatchCheckFileForm, BatchCheckForm,
    _is_program, invalid_batch_file, prepare_batch_file, save_batch,
)
from .admin.check_ai import CheckAiForm, run_single_check
from .models import AICheckBatch, AICheckBatchFile
from .services.check_ai_archive import ArchiveReaderUnavailable, InvalidCheckArchive, read_archive

Status = AICheckBatchFile.Status


class SingleApiCheckForm(CheckAiForm):
    max_input_mib = 5


# A UTF-8 byte in the source can take up to six bytes in a JSON escape.
# Leave room for solution_id and the rest of the JSON envelope.
_MAX_SINGLE_JSON_BODY_BYTES = SingleApiCheckForm.max_input_mib * 1024 * 1024 * 6 + 4096


@require_safe
def api_index(request):
    batch = reverse("dl_check_ai_batch")
    return JsonResponse({
        "service": "Check AI",
        "authorization": "Authorization: Bearer <DL_CHECK_AI_TOKEN>",
        "commands": [
            {"method": "POST", "path": reverse("dl_check_ai_single"), "description": "Проверить одно решение или архив"},
            {"method": "POST", "path": batch, "description": "Отправить архив (RAR, ZIP, 7z) с решениями"},
            {"method": "GET", "path": f"{batch}{{batch_id}}/", "description": "Узнать статус пакета"},
            {"method": "GET", "path": f"{batch}{{batch_id}}/results/?format=json", "description": "Получить результаты пакета в JSON"},
            {"method": "GET", "path": f"{batch}{{batch_id}}/results/", "description": "Скачать ZIP результатов"},
        ],
    }, json_dumps_params={"ensure_ascii": False, "indent": 2})


def _dl_api(view):
    @csrf_exempt
    @never_cache
    @wraps(view)
    def authorized(request, *args, **kwargs):
        token = settings.DL_CHECK_AI_TOKEN
        if not token:
            return JsonResponse({"error": "API проверки на ИИ не настроен."}, status=503)
        scheme, _, supplied = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "bearer" or not constant_time_compare(supplied, token):
            return JsonResponse({"error": "Требуется ключ DL."}, status=401, headers={"WWW-Authenticate": "Bearer"})
        try:
            return view(request, *args, **kwargs)
        except RequestDataTooBig:
            return JsonResponse({"error": "Слишком большой запрос."}, status=413)
        except (MultiPartParserError, TooManyFieldsSent, TooManyFilesSent):
            return JsonResponse({"error": "Некорректная форма запроса."}, status=400)

    return authorized


@_dl_api
@require_POST
def single_check(request):
    files = None
    if request.content_type == "application/json":
        # request.body would apply Django's smaller global memory limit.
        body = request.read(_MAX_SINGLE_JSON_BODY_BYTES + 1)
        if len(body) > _MAX_SINGLE_JSON_BODY_BYTES:
            raise RequestDataTooBig
        try:
            data = json.loads(body)
        except ValueError:
            return JsonResponse({"error": "Не удалось прочитать JSON."}, status=400)
        if not isinstance(data, dict) or not isinstance(data.get("text"), str):
            return JsonResponse({"error": "Передайте текст решения в поле text."}, status=400)
    elif request.content_type == "multipart/form-data":
        data, files = request.POST, request.FILES
        if files and (list(files) != ["file"] or len(files.getlist("file")) != 1):
            return JsonResponse({"error": "Передайте только один файл решения."}, status=400)
    else:
        return JsonResponse({"error": "Используйте JSON или multipart/form-data."}, status=415)

    solution_id = data.get("solution_id")
    if type(solution_id) not in (str, int):
        return JsonResponse({"error": "Укажите solution_id из DL."}, status=400)
    solution_id = str(solution_id).strip()
    if not solution_id or len(solution_id) > 100 or not solution_id.isprintable():
        return JsonResponse({"error": "Некорректный solution_id."}, status=400)

    form = SingleApiCheckForm({"text": data.get("text", ""), "name": f"Решение DL {solution_id}"}, files)
    if not form.is_valid():
        errors = form.errors.get_json_data()
        payload = {"solution_id": solution_id, "errors": errors}
        for error in errors.get("__all__", []):
            if error["code"] == "input_too_large":
                return JsonResponse({**payload, "error": error["message"]}, status=413)
        return JsonResponse(payload, status=400)

    check, result, error, status = run_single_check(None, form.cleaned_data)
    if error:
        return JsonResponse({"solution_id": solution_id, "check_id": check.pk, "error": error}, status=status)
    payload = {"solution_id": solution_id, "check_id": check.pk, **result}
    archive = form.cleaned_data.get("archive")
    if archive:
        payload["archive"] = archive
    return JsonResponse(payload)


def _batch_state(batch):
    counts = batch.files.aggregate(
        total=Count("pk"),
        finished=Count("checked_at"),
        failed=Count("pk", filter=Q(status=Status.ERROR)),
    )
    urls = {"status_url": reverse("dl_check_ai_batch_status", args=[batch.api_id]),
            "results_url": reverse("dl_check_ai_batch_results", args=[batch.api_id])}
    return {
        "batch_id": str(batch.api_id), "status": "done" if counts["finished"] == counts["total"] else "processing",
        **counts, **urls,
    }


def _accepted_batch(batch):
    state = _batch_state(batch)
    return JsonResponse(state, status=202, headers={"Location": state["status_url"], "Retry-After": "3"})


@_dl_api
@require_POST
def submit_batch(request):
    if request.content_type != "multipart/form-data":
        return JsonResponse({"error": "Передайте архив в поле archive формы multipart/form-data."}, status=415)

    form = BatchCheckForm({"name": request.POST.get("name"), "submission_id": request.POST.get("request_id")})
    if not form.is_valid():
        errors = form.errors.get_json_data()
        if "submission_id" in errors:
            errors["request_id"] = errors.pop("submission_id")
        return JsonResponse({"errors": errors}, status=400)
    batch_id = form.cleaned_data["submission_id"] or uuid4()
    existing = AICheckBatch.objects.filter(api_id=batch_id).first()
    if existing:
        return _accepted_batch(existing)

    archives = request.FILES.getlist("archive")
    if len(archives) != 1 or sum(len(uploads) for _, uploads in request.FILES.lists()) != 1:
        return JsonResponse({"error": "Передайте ровно один архив в поле archive."}, status=400)
    archive, = archives
    max_total_bytes = MAX_BATCH_MIB * 1024 * 1024
    if archive.size > max_total_bytes:
        return JsonResponse({"error": f"Размер архива ограничен {MAX_BATCH_MIB} МиБ."}, status=413)

    items = []
    skipped = 0
    try:
        for path, content in read_archive(
            archive, max_files=MAX_BATCH_FILES, max_total_bytes=max_total_bytes,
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
    except InvalidCheckArchive as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except ArchiveReaderUnavailable as exc:
        return JsonResponse({"error": str(exc)}, status=503)
    if not items:
        return JsonResponse({"error": "В архиве нет файлов решений."}, status=400)

    batch = save_batch(items, user=None, name=form.cleaned_data["name"], skipped=skipped, api_id=batch_id)
    return _accepted_batch(batch)


@_dl_api
@require_GET
def batch_status(request, batch_id):
    batch = AICheckBatch.objects.filter(api_id=batch_id).first()
    if batch is None:
        return JsonResponse({"error": "Пакет DL не найден."}, status=404)
    return JsonResponse(_batch_state(batch))


def _result_archive(batch, state):
    buffer = BytesIO()
    manifest = {**state, "files": []}
    with ZipFile(buffer, "w", compression=ZIP_DEFLATED) as archive:
        for item in batch.files.defer("source_text").order_by("relative_path", "pk").iterator():
            result_file = f"results/{item.pk}.json"
            entry = {"path": item.relative_path, "status": item.status, "result_file": result_file}
            manifest["files"].append(entry)
            result = {**entry, "result": item.result if item.status == Status.DONE else None,
                      "error": item.error or None, "duration_seconds": item.duration_seconds}
            archive.writestr(result_file, json.dumps(result, ensure_ascii=False))
        archive.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False))
    buffer.seek(0)
    return FileResponse(buffer, as_attachment=True, filename=f"check-ai-{batch.api_id}.zip", content_type="application/zip")


def _results_json(batch):
    files = list(batch.files.order_by("relative_path").values("relative_path", "status", "result"))
    ids = []
    for file in files:
        path = file["relative_path"]
        # Экспорт DL добавляет пару идентификаторов к имени файла решения.
        match = re.search(r"\(uid=(\d+),\s*qid=(\d+)\)\.[^./]+$", path, re.IGNORECASE)
        ids.append(f"uid={match[1]},qid={match[2]}" if match else path.split("/", 1)[0])
    id_counts = Counter(ids)
    outcomes = []
    for file, solution_id in zip(files, ids):
        # Если первая папка общая, полный путь сохраняет уникальность результата.
        if id_counts[solution_id] > 1:
            solution_id = file["relative_path"]
        status = file["status"]
        percent_ai = None
        if status == Status.DONE:
            percent_ai = file["result"].get("ai_percent")
            if file["result"].get("short_input"):
                status = "insufficient_data"
        outcomes.append({"id": solution_id, "status": status, "percent_ai": percent_ai})
    return JsonResponse(outcomes, safe=False)


@_dl_api
@require_GET
def batch_results(request, batch_id):
    batch = AICheckBatch.objects.filter(api_id=batch_id).first()
    if batch is None:
        return JsonResponse({"error": "Пакет DL не найден."}, status=404)
    state = _batch_state(batch)
    if state["status"] != "done":
        return JsonResponse({**state, "error": "Пакет ещё проверяется."}, status=409, headers={"Retry-After": "3"})
    if request.GET.get("format") == "json":
        return _results_json(batch)
    return _result_archive(batch, state)
