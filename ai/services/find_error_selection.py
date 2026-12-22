"""Двухшаговый выбор задач и программ для «Пакетного поиска ошибок».

Задачи — это ``FindErrorCaseGroup`` (задача DL/папка датасета), программы —
``FindErrorCase``. Страница сначала выбирает задачи (DL / ZIP / база), затем
программы (DL / ZIP / база) и только после этого запускает прогон.

ZIP не хранится постоянно: он распаковывается безопасным
``find_error_import.safe_extract_zip`` во временную папку, а страница получает
короткоживущий токен. Токен привязан к пользователю и живёт 24 часа; после
импорта выбранных записей папка удаляется.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import tempfile
import time
from pathlib import Path

from django.core.cache import cache
from django.db.models import Count, Q

from ai.integrations import dl_api_client
from ai.core.constants import AI_CACHE_KEY_PREFIX
from ..models import (
    FindErrorCase,
    FindErrorCaseGroup,
    FindErrorImportBatch,
    ProgrammingLanguage,
)
from .find_error_import import (
    FindErrorImportError,
    _ERROR_FILE_RE,
    _REFERENCE_NAMES,
    _URL_CID_RE,
    _URL_NID_RE,
    _api_reference,
    read_error_labels,
    read_text,
    safe_extract_zip,
    source_hash,
    upsert_case,
    upsert_group,
)
from .task_registry import _guess_extension, _guess_topic_from_path

UPLOAD_DIR_PREFIX = "find-error-upload-"
UPLOAD_CACHE_KEY = f"{AI_CACHE_KEY_PREFIX}:find_error_upload"
UPLOAD_TTL_SECONDS = 24 * 60 * 60
MAX_SELECTION_TASKS = 500
MAX_SELECTION_PROGRAMS = 2000
MAX_DL_PROGRAMS_PER_TASK = 500
_MAX_STATEMENT_PREVIEW = 300
_TEXT_SERVICE_NAMES = {"info.txt", "task.txt", "statement.txt", "url.txt"}


class FindErrorSelectionError(ValueError):
    """Понятная человеку ошибка выбора задач/программ."""


# ── payloads ────────────────────────────────────────────────────────────────

def group_payload(group: FindErrorCaseGroup) -> dict:
    statement = (group.statement or "").strip()
    cases_count = getattr(group, "cases_count", None)
    if cases_count is None:
        cases_count = group.cases.count()
    return {
        "id": group.pk,
        "name": group.name,
        "dataset": group.dataset,
        "source_ref": group.source_ref,
        "language_id": group.programming_language_id,
        "language": (
            group.programming_language.language_name
            if group.programming_language_id else ""
        ),
        "topic_name": group.topic_name or "",
        "extension": group.file_extension or "",
        "dl_node_id": group.dl_node_id,
        "dl_course_id": group.dl_course_id,
        "dl_task_id": group.dl_task_id,
        "has_statement": bool(statement),
        "statement_preview": statement[:_MAX_STATEMENT_PREVIEW],
        "has_reference": bool((group.reference_code or "").strip()),
        "cases_count": cases_count,
    }


def case_payload(case: FindErrorCase) -> dict:
    group = case.group
    return {
        "id": case.pk,
        "name": case.name,
        "ref": case.source_ref,
        "group": group.name,
        "group_id": group.pk,
        "status": case.status,
        "labels_status": case.labels_status,
        "codes": sorted(label.code for label in case.labels.all()),
        "has_statement": bool((group.statement or "").strip()),
        "has_reference": bool((group.reference_code or "").strip()),
    }


# ── токены временных архивов ────────────────────────────────────────────────

def _cleanup_old_uploads() -> None:
    base = Path(tempfile.gettempdir())
    cutoff = time.time() - UPLOAD_TTL_SECONDS
    for path in base.glob(f"{UPLOAD_DIR_PREFIX}*"):
        try:
            if path.is_dir() and path.stat().st_mtime < cutoff:
                shutil.rmtree(path, ignore_errors=True)
        except OSError:
            continue


def _register_upload(root: Path, *, user, manifest: dict) -> str:
    token = secrets.token_urlsafe(24)
    (root / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8",
    )
    cache.set(
        f"{UPLOAD_CACHE_KEY}:{token}",
        {"user_id": getattr(user, "pk", None), "root": str(root)},
        timeout=UPLOAD_TTL_SECONDS,
    )
    return token


def _load_upload(token: str, user) -> tuple[Path, dict]:
    if not token:
        raise FindErrorSelectionError("Архив не загружен или токен потерян.")
    entry = cache.get(f"{UPLOAD_CACHE_KEY}:{token}")
    if not entry:
        raise FindErrorSelectionError(
            "Архив устарел — разберите его заново."
        )
    owner_id = entry.get("user_id")
    if owner_id is not None and getattr(user, "pk", None) != owner_id:
        raise FindErrorSelectionError("Этот архив загружен другим пользователем.")
    root = Path(entry["root"])
    manifest_path = root / "manifest.json"
    if not manifest_path.is_file():
        raise FindErrorSelectionError("Данные архива потеряны — разберите его заново.")
    return root, json.loads(manifest_path.read_text(encoding="utf-8"))


def _delete_upload(token: str) -> None:
    entry = cache.get(f"{UPLOAD_CACHE_KEY}:{token}")
    if entry:
        shutil.rmtree(entry.get("root") or "", ignore_errors=True)
        cache.delete(f"{UPLOAD_CACHE_KEY}:{token}")


def _safe_file(root: Path, relative: str) -> Path:
    # Только файлы из манифеста, без выхода за пределы распакованной папки.
    path = (root / "unpacked" / relative).resolve()
    root_resolved = (root / "unpacked").resolve()
    if not path.is_relative_to(root_resolved) or not path.is_file():
        raise FindErrorSelectionError(f"Файл не найден в архиве: {relative}")
    return path


# ── разбор архива ───────────────────────────────────────────────────────────

def _parse_url_line(line: str) -> tuple[int | None, int | None, bool]:
    text = (line or "").strip()
    nid_match = _URL_NID_RE.search(text)
    cid_match = _URL_CID_RE.search(text)
    is_url = bool(
        nid_match or text.lower().startswith(("http://", "https://"))
    )
    return (
        int(nid_match.group(1)) if nid_match else None,
        int(cid_match.group(1)) if cid_match else None,
        is_url,
    )


def _legacy_task_for_dir(path: Path) -> dict | None:
    """Старый формат: ``url.txt`` + ``info.txt`` + программы/1.mpc."""
    url_path = path / "url.txt"
    if not url_path.is_file():
        return None
    url_text = read_text(url_path)
    lines = url_text.splitlines()
    if not lines:
        return None
    node_id, course_id, is_url = _parse_url_line(lines[0])
    if not is_url:
        return None
    statement = ""
    for name in ("info.txt", "task.txt", "statement.txt"):
        candidate = path / name
        if candidate.is_file():
            statement = read_text(candidate).strip()
            break
    if not statement:
        statement = "\n".join(lines[1:]).strip()
    return {
        "path": path.name,
        "name": path.name or "Задача",
        "statement": statement,
        "node_id": node_id,
        "course_id": course_id,
        "source": "archive",
    }


def _collect_tasks(root: Path) -> list[dict]:
    """Найти задачи: новые ``*.txt`` с URL в первой строке + старый формат."""
    tasks: dict[str, dict] = {}
    consumed: set[Path] = set()

    for directory in [root, *[p for p in root.rglob("*") if p.is_dir()]]:
        legacy = _legacy_task_for_dir(directory)
        if legacy is not None:
            rel = directory.relative_to(root).as_posix()
            legacy["path"] = "" if rel == "." else rel
            tasks[legacy["path"] or "."] = legacy
            consumed.update(directory.glob("*.txt"))

    for path in sorted(root.rglob("*.txt")):
        if path in consumed or _ERROR_FILE_RE.match(path.name):
            continue
        if path.name.lower() in _TEXT_SERVICE_NAMES:
            continue
        text = read_text(path)
        lines = text.splitlines()
        if not lines:
            continue
        node_id, course_id, is_url = _parse_url_line(lines[0])
        if not is_url:
            continue
        statement = "\n".join(lines[1:]).strip()
        rel = path.relative_to(root).as_posix()
        tasks[rel] = {
            "path": rel,
            "name": path.stem or path.parent.name or "Задача",
            "statement": statement,
            "node_id": node_id,
            "course_id": course_id,
            "source": "archive",
        }

    result = sorted(tasks.values(), key=lambda task: (task["name"].lower(), task["path"]))
    if not result:
        raise FindErrorImportError(
            "В архиве не найдено задач: ожидается .txt, первая строка которого — "
            "ссылка на задачу DL (nid=…), а ниже — условие."
        )
    return result


def _build_tree(entries: list[tuple[list[str], dict]]) -> list[dict]:
    root = {"children": [], "_map": {}}

    for parts, leaf in entries:
        node = root
        prefix: list[str] = []
        for part in parts:
            prefix.append(part)
            child = node["_map"].get(part)
            if child is None:
                child = {
                    "name": part,
                    "path": "/".join(prefix),
                    "is_folder": True,
                    "children": [],
                    "_map": {},
                }
                node["_map"][part] = child
                node["children"].append(child)
            node = child
        node["children"].append(leaf)

    def strip(node):
        node.pop("_map", None)
        children = node.get("children")
        if children is not None:
            for child in children:
                strip(child)
            children.sort(key=lambda item: (
                0 if item.get("is_folder") else 1,
                (item.get("name") or "").lower(),
            ))
        return node

    stripped = [strip(child) for child in root["children"]]
    stripped.sort(key=lambda item: (
        0 if item.get("is_folder") else 1,
        (item.get("name") or "").lower(),
    ))
    return stripped


def _tasks_tree(tasks: list[dict]) -> list[dict]:
    entries = []
    for task in tasks:
        rel = task["path"]
        if rel in ("", "."):
            parts, name = [], task["name"]
        else:
            path = Path(rel)
            if path.suffix.lower() == ".txt":
                parts = list(path.parent.parts) if path.parent.as_posix() != "." else []
                name = task["name"]
            else:
                parts = list(path.parent.parts) if path.parent.as_posix() != "." else []
                name = task["name"]
        leaf = {
            "name": name,
            "path": rel,
            "is_folder": False,
            "kind": "task",
            "node_id": task.get("node_id"),
            "course_id": task.get("course_id"),
            "statement_preview": (task.get("statement") or "")[:_MAX_STATEMENT_PREVIEW],
        }
        entries.append((parts, leaf))
    return _build_tree(entries)


def _suggest_group(
    file_path: Path,
    root: Path,
    by_nid: dict[int, int],
    by_name: dict[str, int],
) -> int | None:
    parent = file_path.parent
    root_resolved = root.resolve()
    while True:
        for txt in parent.glob("*.txt"):
            lines = read_text(txt).splitlines()
            if not lines:
                continue
            node_id, _course_id, _is_url = _parse_url_line(lines[0])
            if node_id and node_id in by_nid:
                return by_nid[node_id]
        if parent.name.lower() in by_name:
            return by_name[parent.name.lower()]
        if parent.resolve() == root_resolved:
            break
        parent = parent.parent
    return None


def _programs_tree(
    root: Path, files: list[Path], groups: list[FindErrorCaseGroup],
) -> list[dict]:
    by_nid = {
        group.dl_node_id: group.pk
        for group in groups
        if group.dl_node_id
    }
    by_name = {group.name.strip().lower(): group.pk for group in groups}
    entries = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        parent = path.parent.relative_to(root)
        parts = list(parent.parts) if parent.as_posix() != "." else []
        leaf = {
            "name": path.name,
            "path": rel,
            "is_folder": False,
            "kind": "program",
            "extension": path.suffix.lower(),
            "folder_path": parent.as_posix() if parent.as_posix() != "." else "",
            "suggested_group_id": _suggest_group(path, root, by_nid, by_name),
        }
        entries.append((parts, leaf))
    return _build_tree(entries)


def inspect_archive(
    *, uploaded_file, user, mode: str, extension: str = "",
    dataset_key: str = "", groups: list[FindErrorCaseGroup] | None = None,
) -> dict:
    """Распаковать ZIP и вернуть дерево для выбора задач или программ."""
    if uploaded_file is None:
        raise FindErrorSelectionError("Файл архива не передан.")
    if mode not in ("tasks", "programs"):
        raise FindErrorSelectionError("Неизвестный режим разбора архива.")

    data = uploaded_file.read()
    if not data:
        raise FindErrorSelectionError("Архив пуст.")
    _cleanup_old_uploads()

    root = Path(tempfile.mkdtemp(prefix=UPLOAD_DIR_PREFIX))
    unpacked = root / "unpacked"
    try:
        safe_extract_zip(data, unpacked)
        dataset = (dataset_key or "").strip() or (
            f"archive_{Path(getattr(uploaded_file, 'name', '') or 'upload').stem}"
        )
        if mode == "tasks":
            tasks = _collect_tasks(unpacked)
            tree = _tasks_tree(tasks)
            manifest = {
                "mode": "tasks",
                "dataset": dataset,
                "tasks": tasks,
                "tree": tree,
            }
            counts = {"tasks": len(tasks)}
        else:
            extension = (extension or "").lower()
            if not extension:
                raise FindErrorSelectionError("Выберите язык программирования.")
            files = [
                path for path in sorted(unpacked.rglob("*"))
                if path.is_file() and path.suffix.lower() == extension
            ]
            tree = _programs_tree(unpacked, files, groups or [])
            manifest = {
                "mode": "programs",
                "dataset": dataset,
                "extension": extension,
                "files": [path.relative_to(unpacked).as_posix() for path in files],
                "tree": tree,
            }
            counts = {"files": len(files)}
        token = _register_upload(root, user=user, manifest=manifest)
        return {
            "token": token,
            "dataset": dataset,
            "tree": tree,
            "counts": counts,
        }
    except Exception:
        shutil.rmtree(root, ignore_errors=True)
        raise


# ── сохранение выбранных задач ──────────────────────────────────────────────

def _language_extension(language_id) -> tuple[ProgrammingLanguage, str]:
    language = ProgrammingLanguage.objects.filter(pk=language_id).first()
    if language is None:
        raise FindErrorSelectionError("Выберите язык программирования.")
    extension = _guess_extension(language.language_name)
    if not extension:
        raise FindErrorSelectionError(
            f"Для языка «{language.language_name}» не определено расширение файла."
        )
    return language, extension


def _set_group_language(group, language, extension):
    group.programming_language = language
    group.file_extension = extension
    group.save(update_fields=[
        "programming_language", "file_extension", "updated_at",
    ])


def _group_for_language(group, language, extension):
    """Группа для выбранного языка без перезаписи чужой.

    Одна задача DL может допускать и .mpc, и .i86. ``source_ref`` у группы
    один, поэтому при импорте второго языка нельзя менять язык уже
    размеченной группы — создаём language-scoped копию
    (``source_ref`` + ``__<language_id>``). Если группа ещё пустая/без языка,
    просто обновляем её.
    """
    same_language = (
        group.programming_language_id in (None, language.pk)
    )
    has_cases = group.cases.exists()
    if same_language or not has_cases:
        _set_group_language(group, language, extension)
        return group

    scoped_ref = f"{group.source_ref}__{language.pk}"
    scoped = FindErrorCaseGroup.objects.filter(source_ref=scoped_ref).first()
    if scoped is None:
        # Эталон другого языка не переносим: для .i86 нужен correct.i86,
        # а не correct.mpc исходной группы.
        same_extension = (
            (group.file_extension or "").lower()
            == (extension or "").lower()
        )
        scoped = FindErrorCaseGroup.objects.create(
            dataset=group.dataset,
            name=group.name,
            source_ref=scoped_ref,
            source_kind=group.source_kind,
            import_batch=group.import_batch,
            dl_node_id=group.dl_node_id,
            dl_course_id=group.dl_course_id,
            dl_task_id=group.dl_task_id,
            topic_name=group.topic_name,
            statement=group.statement,
            statement_source=group.statement_source,
            reference_code=group.reference_code if same_extension else "",
            reference_source=group.reference_source if same_extension else "",
            reference_hash=group.reference_hash if same_extension else "",
        )
    _set_group_language(scoped, language, extension)
    return scoped


def _archive_reference(base: Path, extension: str) -> str:
    # Только эталоны выбранного языка: в смешанном архиве correct.mpc не
    # должен подхватываться как эталон для .i86.
    if extension:
        names = {
            f"correct{extension}", f"reference{extension}",
            f"solution{extension}",
        }
    else:
        names = set(_REFERENCE_NAMES)
    for name in names:
        candidate = base / name
        if candidate.is_file():
            return read_text(candidate).strip()
    nested = base / "correct" / f"1{extension}"
    if nested.is_file():
        return read_text(nested).strip()
    return ""


def import_selected_dl_tasks(
    *, user, session_id: str, course_id: int, node_ids: list[int],
    language_id,
) -> dict:
    """Создать/обновить задачи из DL без импорта программ."""
    if not session_id:
        raise FindErrorSelectionError("Нужна активная сессия DL (DLSID).")
    language, extension = _language_extension(language_id)
    groups, errors = [], []
    for raw_node_id in node_ids or ():
        try:
            node_id = int(raw_node_id)
        except (TypeError, ValueError):
            continue
        try:
            data = dl_api_client.fetch_task_info(
                node_id, session_id, course_id=int(course_id),
            )
        except dl_api_client.DLApiError as exc:
            errors.append({"node_id": node_id, "error": str(exc)})
            continue
        name = (data.get("name") or f"DL {node_id}").strip()
        statement = (data.get("statement") or "").strip()
        parsed = {
            "name": name,
            "statement": statement,
            "statement_source": "dl",
            "node_id": node_id,
            "course_id": int(course_id),
            "file_extension": extension,
            "cases": [],
        }
        group = upsert_group(
            dataset=f"dl_api_{int(course_id)}",
            source_ref=f"dl_api_{int(course_id)}/{node_id}",
            parsed=parsed,
            user=user,
            batch=None,
            source_kind=FindErrorImportBatch.SOURCE_DL_API,
        )
        group = _group_for_language(group, language, extension)
        topic = _guess_topic_from_path(data.get("path") or "", language.pk)
        if topic and not group.topic_name:
            group.topic_name = topic.topic_name_ru
            group.save(update_fields=["topic_name", "updated_at"])
        if data.get("taskId"):
            group.dl_task_id = int(data["taskId"])
            group.save(update_fields=["dl_task_id", "updated_at"])
        groups.append(group_payload(group))
    if not groups:
        raise FindErrorSelectionError(
            errors[0]["error"] if errors else "Не выбрано ни одной задачи."
        )
    return {"groups": groups, "errors": errors}


def import_selected_archive_tasks(
    *, token: str, user, paths: list[str], language_id,
) -> dict:
    root, manifest = _load_upload(token, user)
    if manifest.get("mode") != "tasks":
        raise FindErrorSelectionError("Этот архив разобран не для выбора задач.")
    language, extension = _language_extension(language_id)
    by_path = {task["path"]: task for task in manifest.get("tasks") or []}
    selected = []
    for rel in paths or ():
        task = by_path.get(str(rel))
        if task is None:
            raise FindErrorSelectionError(f"Задача не найдена в архиве: {rel}")
        selected.append(task)
    if not selected:
        raise FindErrorSelectionError("Не выбрано ни одной задачи.")

    groups = []
    for task in selected:
        rel = task["path"]
        base = (
            root / "unpacked" / rel
            if rel not in ("", ".")
            else root / "unpacked"
        )
        if base.is_file():
            base = base.parent
        parsed = {
            "name": task["name"],
            "statement": task.get("statement") or "",
            # В модели нет отдельного choice «архив»; info_txt — ближайший
            # существующий источник без миграции choices.
            "statement_source": "info_txt",
            "node_id": task.get("node_id"),
            "course_id": task.get("course_id"),
            "file_extension": extension,
            "reference": _archive_reference(base, extension),
            "reference_source": "archive",
            "cases": [],
        }
        group = upsert_group(
            dataset=manifest["dataset"],
            source_ref=f"{manifest['dataset']}/{rel}",
            parsed=parsed,
            user=user,
            batch=None,
            source_kind=FindErrorImportBatch.SOURCE_ARCHIVE,
        )
        group = _group_for_language(group, language, extension)
        topic = _guess_topic_from_path(rel, language.pk)
        if topic and not group.topic_name:
            group.topic_name = topic.topic_name_ru
            group.save(update_fields=["topic_name", "updated_at"])
        groups.append(group_payload(group))
    _delete_upload(token)
    return {"groups": groups}


def import_selected_dl_programs(
    *, user, session_id: str, selected: list[dict], language_id,
) -> dict:
    """Сохранить выбранные программы, полученные из DL API."""
    language, extension = _language_extension(language_id)
    group_ids = {
        int(item["group_id"]) for item in selected or ()
        if str(item.get("group_id") or "").strip().isdigit()
    }
    groups = {
        group.pk: group
        for group in FindErrorCaseGroup.objects
        .filter(pk__in=group_ids)
        .select_related("programming_language")
    }
    resolved_groups = {}
    cases = []
    for item in selected or ():
        try:
            group_id = int(item.get("group_id"))
        except (TypeError, ValueError):
            continue
        group = groups.get(group_id)
        if group is None:
            continue
        if group_id not in resolved_groups:
            resolved_groups[group_id] = _group_for_language(
                group, language, extension,
            )
        group = resolved_groups[group_id]
        code = str(item.get("code") or "")
        if not code.strip():
            continue
        digest = str(item.get("code_hash") or source_hash(code, ()))
        queue_id = item.get("queue_id") or 0
        name = str(item.get("name") or f"dl_{queue_id or digest[:8]}")
        case, _created, _updated, _labeled = upsert_case(
            group=group,
            case_ref=f"{group.source_ref}/dl_{queue_id or digest[:8]}",
            name=name,
            code=code,
            labels=None,
            user=user,
        )
        if not (group.reference_code or "").strip():
            reference, reference_source = _api_reference(
                session_id=session_id,
                course_id=group.dl_course_id or 0,
                node_id=group.dl_node_id or 0,
                task_id=group.dl_task_id,
                extension=extension,
            )
            if reference:
                group.reference_code = reference
                group.reference_source = reference_source
                group.reference_hash = source_hash(reference, ())
                group.save(update_fields=[
                    "reference_code", "reference_source", "reference_hash",
                    "updated_at",
                ])
        cases.append(case_payload(case))
    if not cases:
        raise FindErrorSelectionError("Не выбрано ни одной программы.")
    return {"cases": cases}


def import_selected_archive_programs(
    *, token: str, user, selections: list[dict], language_id,
) -> dict:
    root, manifest = _load_upload(token, user)
    if manifest.get("mode") != "programs":
        raise FindErrorSelectionError("Этот архив разобран не для выбора программ.")
    language, extension = _language_extension(language_id)
    if extension != (manifest.get("extension") or extension):
        raise FindErrorSelectionError(
            "Расширение архива не совпадает с выбранным языком — разберите архив заново."
        )
    available = set(manifest.get("files") or [])
    group_ids = {
        int(item["group_id"]) for item in selections or ()
        if str(item.get("group_id") or "").strip().isdigit()
    }
    groups = {
        group.pk: group
        for group in FindErrorCaseGroup.objects.filter(pk__in=group_ids)
    }
    resolved_groups = {}
    cases = []
    for item in selections or ():
        rel = str(item.get("path") or "")
        if rel not in available:
            raise FindErrorSelectionError(f"Файл не найден в архиве: {rel}")
        try:
            group_id = int(item.get("group_id"))
        except (TypeError, ValueError):
            continue
        group = groups.get(group_id)
        if group is None:
            continue
        if group_id not in resolved_groups:
            resolved_groups[group_id] = _group_for_language(
                group, language, extension,
            )
        group = resolved_groups[group_id]
        path = _safe_file(root, rel)
        code = read_text(path)
        name = Path(rel).stem or Path(rel).name
        # error_N.txt лежат рядом с программой (формат A: task/1/1.<ext>).
        # Раньше здесь всегда передавался None — разметка ZIP-импорта терялась,
        # и detection-метрики показывали нули.
        labels = read_error_labels(path.parent)
        if not (group.reference_code or "").strip():
            reference = (
                _archive_reference(path.parent.parent, extension)
                or _archive_reference(path.parent, extension)
            )
            if reference:
                group.reference_code = reference
                group.reference_source = "archive"
                group.reference_hash = source_hash(reference, ())
                group.save(update_fields=[
                    "reference_code", "reference_source", "reference_hash",
                    "updated_at",
                ])
        case, _created, _updated, _labeled = upsert_case(
            group=group,
            case_ref=f"{group.source_ref}/archive/{rel}",
            name=name,
            code=code,
            labels=labels,
            user=user,
        )
        cases.append(case_payload(case))
    if not cases:
        raise FindErrorSelectionError("Не выбрано ни одной программы.")
    _delete_upload(token)
    return {"cases": cases}


# ── получение программ из DL ────────────────────────────────────────────────

def fetch_dl_programs(
    *, session_id: str, group_ids: list[int], extension: str,
    limit_per_task: int = 0,
) -> dict:
    if not session_id:
        raise FindErrorSelectionError("Нужна активная сессия DL (DLSID).")
    extension = (extension or "").strip().lower()
    if not extension:
        raise FindErrorSelectionError("Выберите язык программирования.")
    try:
        ids = [int(value) for value in group_ids or ()]
    except (TypeError, ValueError):
        raise FindErrorSelectionError("Некорректный список задач.")
    groups = list(
        FindErrorCaseGroup.objects
        .filter(pk__in=ids)
        .select_related("programming_language")
        .order_by("name")
    )
    programs, errors = [], []
    for group in groups:
        if not group.dl_node_id or not group.dl_course_id:
            errors.append({
                "group_id": group.pk,
                "error": "У задачи нет nid/cid DL — программы из DL недоступны.",
            })
            continue
        try:
            data = dl_api_client.get_solutions_from_dl(
                session_id,
                int(group.dl_course_id),
                int(group.dl_node_id),
                extension=extension.lstrip("."),
                include_correct=False,
                include_incorrect=True,
            )
        except dl_api_client.DLApiError as exc:
            errors.append({"group_id": group.pk, "error": str(exc)})
            continue
        seen = set()
        count = 0
        for item in data.get("solutions") or ():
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
            programs.append({
                "group_id": group.pk,
                "group_name": group.name,
                "queue_id": queue_id,
                "name": f"dl_{queue_id or digest[:8]}",
                "code": code,
                "code_hash": digest,
            })
            count += 1
            if limit_per_task and count >= int(limit_per_task):
                break
            if count >= MAX_DL_PROGRAMS_PER_TASK:
                break
    return {"programs": programs, "errors": errors}


# ── выбор из базы DL.AI ─────────────────────────────────────────────────────

def search_tasks(
    *, language_id=None, dataset: str = "", query: str = "",
    has_statement: bool = False, has_reference: bool = False,
    limit: int = MAX_SELECTION_TASKS,
) -> dict:
    qs = (
        FindErrorCaseGroup.objects
        .select_related("programming_language")
        .annotate(cases_count=Count("cases"))
    )
    if language_id:
        qs = qs.filter(programming_language_id=language_id)
    if dataset:
        qs = qs.filter(dataset=dataset)
    if has_statement:
        qs = qs.exclude(statement="")
    if has_reference:
        qs = qs.exclude(reference_code="")
    if query:
        qs = qs.filter(
            Q(name__icontains=query)
            | Q(statement__icontains=query)
            | Q(topic_name__icontains=query)
            | Q(source_ref__icontains=query)
        )
    qs = qs.order_by("dataset", "name")
    total = qs.count()
    groups = list(qs[: max(1, int(limit))])
    return {
        "groups": [group_payload(group) for group in groups],
        "total": total,
        "truncated": total > len(groups),
    }


def search_programs(
    *, group_ids: list[int], language_id=None, status: str = "",
    labels_status: str = "", baseline_status: str = "", code=None,
    query: str = "", limit: int = MAX_SELECTION_PROGRAMS,
) -> dict:
    try:
        ids = [int(value) for value in group_ids or ()]
    except (TypeError, ValueError):
        raise FindErrorSelectionError("Некорректный список задач.")
    if not ids:
        return {"cases": [], "total": 0, "truncated": False}
    qs = (
        FindErrorCase.objects
        .filter(group_id__in=ids)
        .select_related("group")
        .prefetch_related("labels")
    )
    if language_id:
        qs = qs.filter(group__programming_language_id=language_id)
    if status:
        qs = qs.filter(status=status)
    if labels_status:
        qs = qs.filter(labels_status=labels_status)
    if baseline_status:
        qs = qs.filter(baseline_status=baseline_status)
    if code:
        qs = qs.filter(labels__code=code)
    if query:
        qs = qs.filter(
            Q(name__icontains=query)
            | Q(source_ref__icontains=query)
            | Q(code__icontains=query)
            | Q(group__name__icontains=query)
            | Q(group__statement__icontains=query)
        )
    qs = qs.distinct().order_by("group__name", "name")
    total = qs.count()
    cases = list(qs[: max(1, int(limit))])
    return {
        "cases": [case_payload(case) for case in cases],
        "total": total,
        "truncated": total > len(cases),
    }
