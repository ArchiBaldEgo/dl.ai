"""Импорт базы «В чём ошибка?» из ZIP-архива или DL API.

Единая точка для двух новых источников кейсов (страница лаборатории):

* ZIP — безопасная распаковка (zip-slip/symlink/zip-bomb/типы файлов),
  разбор формата A (размеченный) и B (без разметки);
* DL API — задачи по курсу/папке/списку nid, ошибочные посылки студентов
  и правильные программы для сравнения.

Оба пути создают ``FindErrorImportBatch`` и обычные
``FindErrorCaseGroup``/``FindErrorCase``, поэтому дальше с ними работает
существующий «Пакетный поиск ошибок». Сам архив после импорта не хранится.
"""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from ai.integrations.dl_api_client import (
    DLApiError,
    fetch_node_tree,
    fetch_task_info,
    fetch_task_solution,
    flatten_node_tree,
    get_solutions_from_dl,
)
from ..models import (
    FindErrorCase,
    FindErrorCaseGroup,
    FindErrorCaseLabel,
    FindErrorImportBatch,
    TaskSolution,
)
from .find_error_catalog import add_error_code, valid_error_codes
from .task_registry import EXTENSION_TO_LANG

MAX_ARCHIVE_BYTES = 200 * 1024 * 1024
MAX_UNCOMPRESSED_BYTES = 1024 * 1024 * 1024
MAX_ARCHIVE_FILES = 10_000
MAX_ZIP_RATIO = 200
# Текстовые файлы (условия/метки) + все расширения языков, допущенных к
# пакетному решению: архивы программ на .pas/.cpp/.i86/.asm и т. п. больше
# не отвергаются распаковщиком.
ALLOWED_SUFFIXES = frozenset(
    {".txt", ".md", ".json"} | set(EXTENSION_TO_LANG)
)
# Мусор, который часто попадает в архив вместе с кодом: кэш Python, служебные
# папки IDE и macOS. Его не нужно ни импортировать, ни считать ошибкой.
IGNORED_DIR_NAMES = frozenset({
    "__pycache__", "__MACOSX", ".git", ".svn", ".hg", ".idea", ".vscode",
})
IGNORED_FILE_NAMES = frozenset({
    ".DS_Store", "Thumbs.db", "desktop.ini",
    ".gitignore", ".gitattributes", ".dockerignore",
})
IGNORED_SUFFIXES = frozenset({".pyc", ".pyo"})
# Имена эталонов в архиве. C-MPA-вариант оставлен для обратной совместимости
# (его импортирует find_error_selection); для остальных языков имя строится
# как «correct<ext>» / «reference<ext>» / «solution<ext>».
_REFERENCE_NAMES = ("correct.mpc", "reference.mpc", "solution.mpc")
_REFERENCE_STEMS = ("correct", "reference", "solution")
# Расширения программ, допущенные к пакетному решению (C-MPA, ассемблер и т. д.).
_PROGRAM_SUFFIXES = tuple(EXTENSION_TO_LANG)
_ERROR_FILE_RE = re.compile(r"^error_(\d+)\.txt$", re.IGNORECASE)
_URL_NID_RE = re.compile(r"nid=(\d+)", re.IGNORECASE)
_URL_CID_RE = re.compile(r"cid=(\d+)", re.IGNORECASE)
_DEFAULT_EXTENSION = ".mpc"


class FindErrorImportError(ValueError):
    """Понятная человеку ошибка импорта (вью превращает в 400 JSON)."""


def read_text(path: Path) -> str:
    """UTF-8 (BOM-aware) с фолбэком cp1251 — датасет смешанный."""
    raw = path.read_bytes()
    for encoding in ("utf-8-sig", "utf-8", "cp1251"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("cp1251", errors="replace")


def source_hash(code: str, labels) -> str:
    """sha256 кода и отсортированных пар (код, текст)."""
    digest = hashlib.sha256()
    digest.update((code or "").strip().encode("utf-8"))
    for code_num, text in sorted(labels or (), key=lambda pair: int(pair[0])):
        digest.update(b"\x00")
        digest.update(f"{code_num}\x00{(text or '').strip()}".encode("utf-8"))
    return digest.hexdigest()


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_ignored_zip_entry(name: str) -> bool:
    """Служебный мусор архива (pycache, IDE, macOS, .pyc) — пропускаем."""
    parts = Path(name.replace("\\", "/")).parts
    if any(part in IGNORED_DIR_NAMES for part in parts[:-1]):
        return True
    if parts and parts[-1] in IGNORED_FILE_NAMES:
        return True
    return Path(name).suffix.lower() in IGNORED_SUFFIXES


def safe_extract_zip(data: bytes, dest: Path) -> None:
    """Распаковать ZIP в ``dest``, отклонив опасные/неподдерживаемые файлы."""
    if len(data) > MAX_ARCHIVE_BYTES:
        raise FindErrorImportError(
            f"Архив больше {MAX_ARCHIVE_BYTES // (1024 * 1024)} МБ."
        )
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise FindErrorImportError("Файл не является ZIP-архивом.") from exc

    infos = archive.infolist()
    if len(infos) > MAX_ARCHIVE_FILES:
        raise FindErrorImportError(
            f"В архиве больше {MAX_ARCHIVE_FILES} файлов."
        )
    total = 0
    for info in infos:
        name = info.filename.replace("\\", "/")
        parts = Path(name).parts
        if name.startswith("/") or ".." in parts or re.match(r"^[A-Za-z]:", name):
            raise FindErrorImportError(f"Небезопасный путь в архиве: {info.filename}")
        if info.is_dir():
            continue
        # Симлинки/устройства: в ZIP это external_attr с Unix-битами.
        mode = (info.external_attr >> 16) & 0o170000
        if mode == 0o120000:
            raise FindErrorImportError(f"Симлинк в архиве запрещён: {info.filename}")
        if mode not in (0, 0o100000):
            raise FindErrorImportError(
                f"Специальный файл в архиве запрещён: {info.filename}"
            )
        if _is_ignored_zip_entry(name):
            continue
        suffix = Path(name).suffix.lower()
        if suffix not in ALLOWED_SUFFIXES:
            raise FindErrorImportError(f"Недопустимый файл в архиве: {info.filename}")
        total += int(info.file_size or 0)
        if total > MAX_UNCOMPRESSED_BYTES:
            raise FindErrorImportError("Распакованный архив слишком большой.")
        compressed = int(info.compress_size or 0)
        if compressed and int(info.file_size or 0) / compressed > MAX_ZIP_RATIO:
            raise FindErrorImportError("Подозрительный коэффициент сжатия (zip-бомба).")

    dest.mkdir(parents=True, exist_ok=True)
    for info in infos:
        if info.is_dir() or _is_ignored_zip_entry(info.filename):
            continue
        target = dest / info.filename.replace("\\", "/")
        target.parent.mkdir(parents=True, exist_ok=True)
        with archive.open(info) as src, open(target, "wb") as out:
            shutil.copyfileobj(src, out)
    archive.close()


def _is_program_file(path: Path) -> bool:
    """Файл программы на языке, допущенном к пакетному решению."""
    return path.is_file() and path.suffix.lower() in EXTENSION_TO_LANG


def _is_reference_file(path: Path) -> bool:
    """correct.<ext> / reference.<ext> / solution.<ext> — это не кейс."""
    return (
        _is_program_file(path)
        and path.stem.lower() in _REFERENCE_STEMS
    )


def _case_program(case_dir: Path) -> Path | None:
    """Программа кейса — ``1<ext>`` (``1.mpc``, ``1.i86``, ``1.asm``…)."""
    if not case_dir.is_dir():
        return None
    for ext in _PROGRAM_SUFFIXES:
        candidate = case_dir / f"1{ext}"
        if candidate.is_file():
            return candidate
    return None


def read_error_labels(directory: Path) -> list[tuple[int, str]] | None:
    """Метки ``error_N.txt`` из каталога кейса.

    ``None`` — файлов разметки нет (разметка НЕИЗВЕСТНА), а не «ошибок нет»:
    для таких кейсов detection-метрики не считаются. Язык программы не важен —
    метки лежат рядом с кодом и читаются одинаково для C-MPA и ассемблера.
    """
    labels = []
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        return None
    for label_path in entries:
        if not label_path.is_file():
            continue
        match = _ERROR_FILE_RE.match(label_path.name)
        if not match:
            continue
        code_num = int(match.group(1))
        text = read_text(label_path).strip()
        if code_num not in valid_error_codes():
            # Новый номер ошибки: добавляем в каталог с описанием из
            # error_N.txt, иначе метка потеряется и метрики не увидят код.
            add_error_code(code_num, text)
        labels.append((code_num, text))
    return labels or None


def _is_group_dir(path: Path) -> bool:
    if not path.is_dir():
        return False
    for child in path.iterdir():
        if _case_program(child) is not None:
            return True
        if _is_program_file(child) and not _is_reference_file(child):
            return True
    return False


def _find_group_dirs(root: Path) -> list[Path]:
    groups = [child for child in root.iterdir() if _is_group_dir(child)]
    if groups:
        # Частый случай: один верхний каталог-обёртка, внутри — задачи.
        if len(groups) == 1 and not any(
            (groups[0] / name).is_file() for name in ("info.txt", "url.txt", "task.txt")
        ):
            nested = [child for child in groups[0].iterdir() if _is_group_dir(child)]
            if nested:
                return nested
        return groups
    if _is_group_dir(root):
        return [root]
    return []


def _statement_for(group_dir: Path) -> tuple[str, str]:
    for name in ("info.txt", "task.txt", "statement.txt"):
        path = group_dir / name
        if path.is_file():
            return read_text(path).strip(), "info_txt"
    return "", ""


def _url_for(group_dir: Path) -> tuple[int | None, int | None]:
    path = group_dir / "url.txt"
    if not path.is_file():
        return None, None
    text = read_text(path)
    nid = _URL_NID_RE.search(text)
    cid = _URL_CID_RE.search(text)
    return (int(nid.group(1)) if nid else None, int(cid.group(1)) if cid else None)


def _reference_for(group_dir: Path, extension: str = "") -> str:
    """Эталон ``correct<ext>``/``reference<ext>``/``solution<ext>``.

    ``extension`` сужает поиск до языка группы; без него перебираем все
    допущенные расширения (``correct.mpc``, ``correct.i86``, …).
    """
    extensions = [extension.lower()] if extension else list(_PROGRAM_SUFFIXES)
    for ext in extensions:
        for stem in _REFERENCE_STEMS:
            path = group_dir / f"{stem}{ext}"
            if path.is_file():
                return read_text(path).strip()
    # Старый расклад: correct/1.mpc (и correct/1<ext> для других языков).
    for ext in extensions:
        nested = group_dir / "correct" / f"1{ext}"
        if nested.is_file():
            return read_text(nested).strip()
    return ""


def _parse_group(group_dir: Path) -> dict:
    statement, statement_source = _statement_for(group_dir)
    node_id, course_id = _url_for(group_dir)
    case_dirs = sorted(
        child for child in group_dir.iterdir()
        if _case_program(child) is not None
    )
    cases = []
    sample = None
    if case_dirs:
        for case_dir in case_dirs:
            program = _case_program(case_dir)
            if program is None:
                continue
            sample = sample or program
            cases.append({
                "name": case_dir.name,
                "code": read_text(program),
                "labels": read_error_labels(case_dir),
            })
    else:
        for path in sorted(group_dir.iterdir()):
            if not _is_program_file(path) or _is_reference_file(path):
                continue
            sample = sample or path
            cases.append({
                "name": path.stem,
                "code": read_text(path),
                # Плоский расклад: метки не привязаны к конкретной программе.
                "labels": None,
            })
    extension = sample.suffix.lower() if sample is not None else _DEFAULT_EXTENSION
    reference = _reference_for(group_dir, extension)
    return {
        "name": group_dir.name,
        "statement": statement,
        "statement_source": statement_source,
        "node_id": node_id,
        "course_id": course_id,
        "reference": reference,
        "file_extension": extension,
        "cases": cases,
    }


def upsert_group(*, dataset, source_ref, parsed, user, batch, source_kind):
    """Создать/обновить группу-задачу по ``source_ref``.

    Публичная операция: используется и одношаговым импортом, и staged-выбором
    задач/программ на странице «Пакетный поиск ошибок».
    """
    group = FindErrorCaseGroup.objects.filter(source_ref=source_ref).first()
    defaults = {
        "dataset": dataset,
        "name": parsed["name"],
        "source_kind": source_kind,
        "import_batch": batch,
        "dl_node_id": parsed.get("node_id"),
        "dl_course_id": parsed.get("course_id"),
        "file_extension": parsed.get("file_extension") or _DEFAULT_EXTENSION,
        "statement": parsed.get("statement") or "",
        "statement_source": parsed.get("statement_source") or "",
        "statement_updated_at": timezone.now() if parsed.get("statement") else None,
    }
    if group is None:
        group = FindErrorCaseGroup.objects.create(source_ref=source_ref, **defaults)
    else:
        for key, value in defaults.items():
            if key == "statement_updated_at":
                continue
            if key in ("statement", "statement_source") and not value:
                # Пустой info.txt не должен затирать условие, уже полученное
                # из DL или введённое в админке.
                continue
            if value is not None:
                setattr(group, key, value)
        if parsed.get("statement"):
            group.statement_updated_at = timezone.now()
        group.save()

    reference = (parsed.get("reference") or "").strip()
    if reference:
        group.reference_code = reference
        group.reference_source = parsed.get("reference_source") or "archive"
        group.reference_hash = source_hash(reference, ())
        group.reference_updated_at = timezone.now()
        group.save(update_fields=[
            "reference_code", "reference_source", "reference_hash",
            "reference_updated_at", "updated_at",
        ])
    return group


def upsert_case(*, group, case_ref, name, code, labels, user):
    """Создать/обновить программу в группе.

    ``labels=None`` — разметка неизвестна; существующая известная разметка
    не затирается. Возвращает ``(case, created, updated, labeled)``.
    """
    digest = source_hash(code or "", labels or ())
    existing = FindErrorCase.objects.filter(source_ref=case_ref).first()
    values = {
        "group": group,
        "name": name,
        "code": code or "",
        "source_hash": digest,
        "labels_status": "known" if labels is not None else "unknown",
        "status": (
            FindErrorCase.STATUS_READY
            if (group.statement or "").strip()
            else FindErrorCase.STATUS_DRAFT
        ),
    }
    created = updated = 0
    if existing is None:
        obj = FindErrorCase.objects.create(
            source_ref=case_ref, created_by=user, **values,
        )
        created = 1
    else:
        # Смена только меток не должна сбрасывать baseline DL-проверки.
        old_code = (existing.code or "").strip()
        new_code = (code or "").strip()
        code_changed = old_code != new_code
        # Импорт без разметки не должен затирать уже размеченный кейс.
        if labels is None and existing.labels_status == "known":
            values["labels_status"] = "known"
        for key, value in values.items():
            setattr(existing, key, value)
        if code_changed:
            # Исходник изменился — прежняя DL-проверка «это не ошибка» больше
            # недействительна; предполётная проверка прогона повторит её.
            existing.baseline_status = "unknown"
            existing.baseline_reason = ""
            existing.baseline_comment = ""
            existing.baseline_queue_id = None
            existing.baseline_checked_at = None
            existing.is_behavioral = None
        existing.save()
        if labels is not None:
            existing.labels.all().delete()
        obj = existing
        updated = 1
    labeled = 0
    if labels is not None:
        FindErrorCaseLabel.objects.bulk_create([
            FindErrorCaseLabel(case=obj, code=code_num, text=text)
            for code_num, text in labels
        ])
        labeled = 1
    return obj, created, updated, labeled


def _create_group_and_cases(*, dataset, source_ref, parsed, user, batch, source_kind):
    group = upsert_group(
        dataset=dataset, source_ref=source_ref, parsed=parsed,
        user=user, batch=batch, source_kind=source_kind,
    )
    created = updated = labeled = 0
    for index, case in enumerate(parsed.get("cases") or (), start=1):
        labels = case.get("labels")
        name = case.get("name") or str(index)
        _obj, was_created, was_updated, was_labeled = upsert_case(
            group=group,
            case_ref=f"{source_ref}/{name}",
            name=name,
            code=case.get("code") or "",
            labels=labels,
            user=user,
        )
        created += was_created
        updated += was_updated
        labeled += was_labeled
    return group, created, updated, labeled


def import_archive(*, uploaded_file, user, dataset_key="") -> FindErrorImportBatch:
    """Импортировать ZIP; вернуть batch с counts и предпросмотром."""
    if uploaded_file is None:
        raise FindErrorImportError("Файл архива не передан.")
    data = uploaded_file.read()
    if not data:
        raise FindErrorImportError("Архив пуст.")
    dataset = (dataset_key or "").strip() or f"archive_{timezone.now():%Y%m%d_%H%M%S}"
    batch = FindErrorImportBatch.objects.create(
        user=user,
        source_kind=FindErrorImportBatch.SOURCE_ARCHIVE,
        status=FindErrorImportBatch.STATUS_IMPORTING,
        dataset_key=dataset,
        original_filename=(getattr(uploaded_file, "name", "") or "")[:255],
        file_size=len(data),
        file_hash=_sha256_bytes(data),
        params={"dataset_key": dataset},
    )
    try:
        with tempfile.TemporaryDirectory(prefix="find-error-zip-") as tmp:
            root = Path(tmp) / "unpacked"
            safe_extract_zip(data, root)
            group_dirs = _find_group_dirs(root)
            if not group_dirs:
                raise FindErrorImportError(
                    "В архиве не найдено задач. Ожидается папка задачи с info.txt "
                    "и программами .mpc (или подпапками с 1.mpc)."
                )
            parsed_groups = [_parse_group(path) for path in group_dirs]
            total_cases = labeled_cases = with_reference = groups = 0
            with transaction.atomic():
                for parsed in parsed_groups:
                    if not parsed["cases"]:
                        continue
                    source_ref = f"{dataset}/{parsed['name']}"
                    _group, created, updated, labeled = _create_group_and_cases(
                        dataset=dataset,
                        source_ref=source_ref,
                        parsed=parsed,
                        user=user,
                        batch=batch,
                        source_kind=FindErrorImportBatch.SOURCE_ARCHIVE,
                    )
                    groups += 1
                    total_cases += created + updated
                    labeled_cases += labeled
                    if (parsed.get("reference") or "").strip():
                        with_reference += 1
            batch.status = FindErrorImportBatch.STATUS_READY
            batch.finished_at = timezone.now()
            batch.counts = {
                "groups": groups,
                "cases": total_cases,
                "labeled_cases": labeled_cases,
                "groups_with_reference": with_reference,
            }
            batch.save(update_fields=["status", "finished_at", "counts"])
            return batch
    except Exception as exc:
        batch.status = FindErrorImportBatch.STATUS_FAILED
        batch.error_message = str(exc)[:4000]
        batch.finished_at = timezone.now()
        batch.save(update_fields=["status", "error_message", "finished_at"])
        if isinstance(exc, FindErrorImportError):
            raise
        raise FindErrorImportError(f"Не удалось импортировать архив: {exc}") from exc


def _api_task_nodes(*, session_id, course_id, folder_node_id=None, node_ids=None):
    ids = []
    for value in node_ids or ():
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    if ids:
        return ids
    if not folder_node_id:
        raise FindErrorImportError("Укажите папку DL или список nid.")
    data = fetch_node_tree(session_id, int(folder_node_id), course_id=course_id)
    return [
        int(node["nodeId"]) for node in flatten_node_tree(data)
        if node.get("nodeId")
    ]


def _api_reference(*, session_id, course_id, node_id, task_id, extension):
    row = (
        TaskSolution.objects.filter(
            task_node_id=node_id,
            verdict=TaskSolution.VERDICT_PASSED,
            file_extension=extension,
        )
        .exclude(code="")
        .order_by("-updated_at")
        .first()
    )
    if row is not None:
        return row.code.strip(), "task_solution_cache"
    if task_id:
        try:
            data = fetch_task_solution(session_id, int(task_id), extension)
            code = str(data.get("solution") or "").strip()
            if code:
                return code, "dl_task"
        except DLApiError:
            pass
    try:
        data = get_solutions_from_dl(
            session_id, course_id, node_id,
            extension=extension.lstrip("."),
            include_correct=True,
            include_incorrect=False,
        )
        candidates = [
            str(item.get("code") or "").strip()
            for item in data.get("solutions") or ()
            if item.get("isCorrect", True) and str(item.get("code") or "").strip()
        ]
        if candidates:
            return min(candidates, key=len), "dl_solution"
    except DLApiError:
        pass
    return "", ""


def import_from_dl_api(*, user, session_id, course_id, folder_node_id=None,
                        node_ids=None, extension=".mpc", limit_per_task=0) -> FindErrorImportBatch:
    """Импортировать задачи и ошибочные посылки из DL API (без разметки)."""
    if not session_id:
        raise FindErrorImportError("Нужна активная сессия DL (DLSID).")
    if not course_id:
        raise FindErrorImportError("Укажите id курса DL.")
    dataset = f"dl_api_{int(course_id)}"
    batch = FindErrorImportBatch.objects.create(
        user=user,
        source_kind=FindErrorImportBatch.SOURCE_DL_API,
        status=FindErrorImportBatch.STATUS_IMPORTING,
        dataset_key=dataset,
        params={
            "course_id": int(course_id),
            "folder_node_id": folder_node_id,
            "node_ids": list(node_ids or ()),
            "extension": extension,
            "limit_per_task": limit_per_task,
        },
    )
    try:
        nodes = _api_task_nodes(
            session_id=session_id, course_id=int(course_id),
            folder_node_id=folder_node_id, node_ids=node_ids,
        )
        if not nodes:
            raise FindErrorImportError("В выбранной папке не найдено задач.")
        total_cases = with_reference = groups = 0
        skipped_nodes = 0
        with transaction.atomic():
            for node_id in nodes:
                try:
                    info = fetch_task_info(
                        node_id, session_id, course_id=int(course_id),
                    )
                except DLApiError as exc:
                    skipped_nodes += 1
                    continue
                statement = (info.get("statement") or "").strip()
                name = (info.get("name") or f"DL {node_id}").strip()
                task_id = info.get("taskId")
                task_id = int(task_id) if task_id else None
                try:
                    solutions = get_solutions_from_dl(
                        session_id, int(course_id), node_id,
                        extension=(extension or ".mpc").lstrip("."),
                        include_correct=False,
                        include_incorrect=True,
                    ).get("solutions") or []
                except DLApiError:
                    skipped_nodes += 1
                    continue
                seen = set()
                cases = []
                for item in solutions:
                    if item.get("isCorrect"):
                        continue
                    code = str(item.get("code") or "").strip()
                    if not code:
                        continue
                    digest = source_hash(code, ())
                    if digest in seen:
                        continue
                    seen.add(digest)
                    queue_id = item.get("queueId") or 0
                    cases.append({
                        "name": f"dl_{queue_id or digest[:8]}",
                        "code": code,
                        "labels": None,
                    })
                    if limit_per_task and len(cases) >= int(limit_per_task):
                        break
                if not cases:
                    continue
                reference, reference_source = _api_reference(
                    session_id=session_id, course_id=int(course_id),
                    node_id=node_id, task_id=task_id,
                    extension=extension or ".mpc",
                )
                parsed = {
                    "name": name,
                    "statement": statement,
                    "statement_source": "dl",
                    "node_id": node_id,
                    "course_id": int(course_id),
                    "reference": reference,
                    "file_extension": extension or ".mpc",
                    "cases": cases,
                }
                source_ref = f"{dataset}/{node_id}"
                _group, created, updated, _labeled = _create_group_and_cases(
                    dataset=dataset, source_ref=source_ref, parsed=parsed,
                    user=user, batch=batch,
                    source_kind=FindErrorImportBatch.SOURCE_DL_API,
                )
                if task_id:
                    FindErrorCaseGroup.objects.filter(pk=_group.pk).update(dl_task_id=task_id)
                if reference:
                    _group.reference_source = reference_source
                    _group.save(update_fields=["reference_source", "updated_at"])
                    with_reference += 1
                groups += 1
                total_cases += created + updated
        batch.status = FindErrorImportBatch.STATUS_READY
        batch.finished_at = timezone.now()
        batch.counts = {
            "groups": groups,
            "skipped_nodes": skipped_nodes,
            "cases": total_cases,
            "labeled_cases": 0,
            "groups_with_reference": with_reference,
        }
        batch.save(update_fields=["status", "finished_at", "counts"])
        return batch
    except Exception as exc:
        batch.status = FindErrorImportBatch.STATUS_FAILED
        batch.error_message = str(exc)[:4000]
        batch.finished_at = timezone.now()
        batch.save(update_fields=["status", "error_message", "finished_at"])
        if isinstance(exc, FindErrorImportError):
            raise
        raise FindErrorImportError(f"Не удалось импортировать из DL API: {exc}") from exc
