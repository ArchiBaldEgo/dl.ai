"""API проверки решений для серверной интеграции с DL."""

import json
import re
from collections import Counter
from datetime import datetime, timezone as dt_timezone
from functools import wraps
from io import BytesIO
from uuid import uuid4
from zipfile import ZIP_DEFLATED, ZipFile

from django.conf import settings
from django.core.exceptions import RequestDataTooBig, TooManyFieldsSent, TooManyFilesSent
from django.db.models import Count, Q
from django.http import FileResponse, JsonResponse
from django.http.multipartparser import MultiPartParserError
from django.urls import reverse
from django.utils import timezone
from django.utils.crypto import constant_time_compare
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST, require_safe

from ai.admin.batch_check import MAX_BATCH_MIB, BatchCheckForm, batch_items_from_archive, save_batch
from ai.admin.check_ai import CheckAiForm, run_single_check
from ai.models import AICheckBatch, AICheckBatchFile
from ai.services.check_ai_archive import ArchiveReaderUnavailable, InvalidCheckArchive
from ai.services.similar_check import (
    SIMILAR_CONFIRM_PERCENT,
    SIMILAR_WINDOW_MINUTES,
    find_matches,
    similar_fields,
)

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
            {"method": "POST", "path": reverse("dl_check_ai_single"),
             "description": "Проверить одно решение: сначала поиск в журнале DL.AI, затем Pangram"},
            {"method": "POST", "path": reverse("dl_check_ai_similar"),
             "description": "Найти похожие сохранённые ответы DL.AI"},
            {"method": "POST", "path": batch, "description": "Отправить архив (RAR, ZIP, 7z) с решениями"},
            {"method": "GET", "path": f"{batch}{{batch_id}}/", "description": "Узнать статус пакета"},
            {"method": "GET", "path": f"{batch}{{batch_id}}/results/?format=json", "description": "Получить краткие результаты пакета в JSON"},
            {"method": "GET", "path": f"{batch}{{batch_id}}/results/?format=details", "description": "Получить результаты по путям файлов с деталями совпадений"},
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


def _solution_payload(request, require_text=True):
    """Тело запроса DL: ``(data, files, ошибка)`` для JSON и multipart.

    ``require_text=False`` нужен поиску похожих: вместо текста он может принять
    ``check_id`` уже сохранённой одиночной проверки, и файл не загружается заново.
    """
    if request.content_type == "application/json":
        # request.body would apply Django's smaller global memory limit.
        body = request.read(_MAX_SINGLE_JSON_BODY_BYTES + 1)
        if len(body) > _MAX_SINGLE_JSON_BODY_BYTES:
            raise RequestDataTooBig
        try:
            data = json.loads(body)
        except ValueError:
            return None, None, JsonResponse({"error": "Не удалось прочитать JSON."}, status=400)
        if not isinstance(data, dict) or (require_text and not isinstance(data.get("text"), str)):
            return None, None, JsonResponse({"error": "Передайте текст решения в поле text."}, status=400)
        return data, None, None
    if request.content_type == "multipart/form-data":
        data, files = request.POST, request.FILES
        if files and (list(files) != ["file"] or len(files.getlist("file")) != 1):
            return None, None, JsonResponse({"error": "Передайте только один файл решения."}, status=400)
        return data, files, None
    return None, None, JsonResponse({"error": "Используйте JSON или multipart/form-data."}, status=415)


def _solution_id(data):
    """Проверенный ``solution_id`` или готовый ответ с ошибкой."""
    solution_id = data.get("solution_id")
    if type(solution_id) not in (str, int):
        return None, JsonResponse({"error": "Укажите solution_id из DL."}, status=400)
    solution_id = str(solution_id).strip()
    if not solution_id or len(solution_id) > 100 or not solution_id.isprintable():
        return None, JsonResponse({"error": "Некорректный solution_id."}, status=400)
    return solution_id, None


def _form_error(solution_id, form):
    """Ответ с ошибками формы; превышение размера — 413, как у одиночной проверки."""
    errors = form.errors.get_json_data()
    payload = {"solution_id": solution_id, "errors": errors}
    for error in errors.get("__all__", []):
        if error["code"] == "input_too_large":
            return JsonResponse({**payload, "error": error["message"]}, status=413)
    return JsonResponse(payload, status=400)


@_dl_api
@require_POST
def single_check(request):
    data, files, error = _solution_payload(request)
    if error is not None:
        return error
    solution_id, error = _solution_id(data)
    if error is not None:
        return error

    form = SingleApiCheckForm({"text": data.get("text", ""), "name": f"Решение DL {solution_id}"}, files)
    if not form.is_valid():
        return _form_error(solution_id, form)
    text = form.cleaned_data["text"]

    try:
        context = _similar_context(data)
    except ValueError as exc:
        return JsonResponse({"solution_id": solution_id, "error": str(exc)}, status=400)
    matches = find_matches(text=text, **context) if context else []
    if matches and matches[0].percent >= SIMILAR_CONFIRM_PERCENT:
        # Такой же код уже есть в журнале DL.AI: Pangram не тратим.
        return JsonResponse({
            "solution_id": solution_id,
            "similar_confirmed": True,
            "pangram_skipped": True,
            **similar_fields(matches),
        })

    check, result, error, status = run_single_check(None, form.cleaned_data)
    payload = {"solution_id": solution_id, "check_id": check.pk}
    if context:
        payload.update(similar_fields(matches))
        payload["similar_confirmed"] = False
    if error:
        return JsonResponse({**payload, "error": error}, status=status)
    return JsonResponse({**payload, **result})


def _positive_int(value):
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _submitted_at(value):
    """Время сдачи из DL: epoch (сек/мс) или ISO 8601 с часовым поясом.

    Наивное ISO считается UTC: DL присылает epoch, а если строка без
    смещения — догадываться о часовом поясе сервера нельзя.
    """
    if value in (None, ""):
        return None
    if isinstance(value, bool):
        raise ValueError("Некорректное submitted_at.")
    if isinstance(value, (int, float)):
        timestamp = float(value)
        if timestamp > 1e11:  # миллисекунды
            timestamp /= 1000.0
        return datetime.fromtimestamp(timestamp, tz=dt_timezone.utc)
    text = str(value).strip()
    if text.isdigit():
        return _submitted_at(int(text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Некорректное submitted_at.") from exc
    if timezone.is_naive(parsed):
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    return parsed


def _similar_context(data):
    """Контекст сдачи для поиска похожих ответов; None — нечего искать."""
    task_node_id = _positive_int(data.get("task_node_id"))
    user_id = str(data.get("user_id") or "").strip()[:100]
    submitted_at = _submitted_at(data.get("submitted_at"))
    window = _positive_int(data.get("window_minutes")) or SIMILAR_WINDOW_MINUTES
    if task_node_id is None and not user_id and submitted_at is None:
        return None
    return {
        "task_node_id": task_node_id,
        "user_id": user_id,
        "submitted_at": submitted_at,
        "window_minutes": max(1, min(window, 24 * 60)),
    }


def _stored_solution_text(check_id):
    """Текст уже сохранённой одиночной проверки: повторно файл не загружается."""
    check = AICheckBatch.objects.filter(pk=check_id, kind=AICheckBatch.Kind.SINGLE).first()
    if check is None:
        return None
    stored = check.files.order_by("pk").values_list("source_text", flat=True).first()
    if not stored or not stored.strip():
        return None
    return stored


@_dl_api
@require_POST
def similar_check(request):
    """Похожие сохранённые ответы DL.AI для решения из протокола DL.

    Предпочтительно передать ``check_id`` из ответа одиночной проверки: тогда
    решение не загружается второй раз. ``text``/файл остаются для ручных запросов.
    """
    data, files, error = _solution_payload(request, require_text=False)
    if error is not None:
        return error
    solution_id, error = _solution_id(data)
    if error is not None:
        return error

    raw_check_id = data.get("check_id")
    if raw_check_id not in (None, ""):
        check_id = _positive_int(raw_check_id)
        if check_id is None:
            return JsonResponse({"solution_id": solution_id, "error": "Некорректный check_id."}, status=400)
        text = _stored_solution_text(check_id)
        if text is None:
            return JsonResponse({"solution_id": solution_id, "error": "Проверка не найдена."}, status=404)
    else:
        form = SingleApiCheckForm({"text": data.get("text", ""), "name": f"Решение DL {solution_id}"}, files)
        if not form.is_valid():
            return _form_error(solution_id, form)
        text = form.cleaned_data["text"]

    try:
        context = _similar_context(data)
    except ValueError as exc:
        return JsonResponse({"solution_id": solution_id, "error": str(exc)}, status=400)
    if context is None:
        return JsonResponse({
            "solution_id": solution_id,
            "error": "Укажите task_node_id, user_id или submitted_at.",
        }, status=400)

    matches = find_matches(text=text, **context)
    return JsonResponse({
        "solution_id": solution_id,
        "checked_at": timezone.now().isoformat(),
        "window_minutes": context["window_minutes"],
        "similar_confirmed": bool(matches and matches[0].percent >= SIMILAR_CONFIRM_PERCENT),
        "matches": [match.as_dict() for match in matches],
    })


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


def _apply_batch_context(items, raw_context):
    if raw_context is None:
        return
    contexts = json.loads(raw_context)
    if not isinstance(contexts, dict) or set(contexts) != {item.relative_path for item in items}:
        raise ValueError("file_context должен содержать контекст каждого файла архива.")
    for item in items:
        raw = contexts[item.relative_path]
        if not isinstance(raw, dict):
            raise ValueError("Некорректный контекст файла.")
        context = _similar_context(raw)
        if not context:
            raise ValueError("В контексте файла нет задания, автора или времени сдачи.")
        if context["submitted_at"] is not None:
            context["submitted_at"] = context["submitted_at"].isoformat()
        if item.status == Status.QUEUED:
            item.result["_dl_context"] = context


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

    try:
        items, skipped = batch_items_from_archive(archive)
    except InvalidCheckArchive as exc:
        return JsonResponse({"error": str(exc)}, status=400)
    except ArchiveReaderUnavailable as exc:
        return JsonResponse({"error": str(exc)}, status=503)
    if not items:
        return JsonResponse({"error": "В архиве нет файлов решений."}, status=400)

    try:
        _apply_batch_context(items, request.POST.get("file_context"))
    except (ValueError, OverflowError, OSError):
        return JsonResponse({"error": "Некорректный file_context: проверьте пути и контекст сдачи."}, status=400)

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
    # Если в пакете только одно задание (qid), включаем его номер в имя архива.
    qids = set()
    for item in batch.files.only("relative_path").iterator():
        match = re.search(r"qid=(\d+)", item.relative_path or "")
        if match:
            qids.add(match.group(1))
    if len(qids) == 1:
        filename = f"check-ai-task-{next(iter(qids))}.zip"
    else:
        filename = f"check-ai-{batch.api_id}.zip"
    buffer.seek(0)
    return FileResponse(buffer, as_attachment=True, filename=filename, content_type="application/zip")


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
        confirmed = False
        if status == Status.DONE:
            percent_ai = file["result"].get("ai_percent")
            confirmed = bool(file["result"].get("similar_confirmed"))
            # Подтверждённое совпадение не зависит от длины текста: код совпал с
            # сохранённым ответом DL.AI, поэтому "мало данных" здесь неверно.
            if file["result"].get("short_input") and not confirmed:
                status = "insufficient_data"
        outcomes.append({
            "id": solution_id, "status": status, "percent_ai": percent_ai,
            "similar_confirmed": confirmed,
        })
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
    if request.GET.get("format") == "details":
        fields = (
            "ai_percent", "short_input", "similar_confirmed", "similar_percent",
            "similar_kind", "similar_author", "similar_sent_at", "similar_delta_seconds",
        )
        return JsonResponse({"files": [
            {"path": item.relative_path, "error": (item.error or "Не удалось проверить файл.")
             if item.status == Status.ERROR else None,
             "result": {key: item.result[key] for key in fields if key in item.result}
             if item.status == Status.DONE else None}
            for item in batch.files.only("relative_path", "status", "error", "result").order_by("relative_path")
        ]})
    return _result_archive(batch, state)
