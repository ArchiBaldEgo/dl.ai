"""Единый сервис автосбора ошибочных программ в ``FindErrorCase``.

Источники (см. ТЗ курсовой):
* ``find_error`` — режим «В чём ошибка» (студент прислал код, ИИ дал разбор);
* ``solve_dl``   — ручная отправка решения из «Реши задачу» на DL (провал);
* ``arm_batch``  — пакетное тестирование ИИ в ARM (провал пары);
* ``dl_api``     — будущий запрос к DL за ошибочными решениями по задаче;
* ``archive``    — импорт из архива (этот путь идёт через management command,
  здесь оставлен для единообразия).

Сервис идемпотентен: одинаковый код в одной группе не плодит дубли
(ключ — ``source_hash`` = sha256 кода). Метки (``FindErrorCaseLabel``)
добавляются только если их ещё нет — ручные правки в админке не затираются.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import datetime

from django.db import IntegrityError
from django.utils import timezone

from ai.models import (
    FindErrorCase,
    FindErrorCaseGroup,
    FindErrorCaseLabel,
    ProgrammingLanguage,
    Topic,
)
from ai.services.find_error_catalog import ERROR_CATALOG, VALID_ERROR_CODES

# Источники (для source_ref и notes).
SOURCE_FIND_ERROR = "find_error"
SOURCE_SOLVE_DL = "solve_dl"
SOURCE_ARM_BATCH = "arm_batch"
SOURCE_DL_API = "dl_api"
SOURCE_ARCHIVE = "archive"
NOTES_MAX_CHARS = 8000

_SLUG_RE = re.compile(r"[^0-9A-Za-zА-Яа-яЁё_.-]+")


def _slug(value: str, limit: int = 80) -> str:
    text = _SLUG_RE.sub("_", (value or "").strip()).strip("_")
    return (text or "x")[:limit]


def _code_hash(code: str) -> str:
    """sha256 нормализованного кода — ключ идемпотентности кейса."""
    return hashlib.sha256((code or "").strip().encode("utf-8")).hexdigest()


def _resolve_language(programming_language) -> ProgrammingLanguage | None:
    """Принять объект ProgrammingLanguage, id или имя → объект или None."""
    if programming_language is None or programming_language == "":
        return None
    if isinstance(programming_language, ProgrammingLanguage):
        return programming_language
    if isinstance(programming_language, int) or str(programming_language).isdigit():
        return ProgrammingLanguage.objects.filter(pk=int(programming_language)).first()
    text = str(programming_language).strip()
    return ProgrammingLanguage.objects.filter(language_name__iexact=text).first()


def _group_ref(source: str, dl_node_id, lang, topic_name: str) -> str:
    node = str(dl_node_id) if dl_node_id else "no-node"
    lang_slug = _slug(getattr(lang, "language_name", "") or "no-lang")
    topic_slug = _slug(topic_name or "no-topic")
    return f"auto/{source}/{node}/{lang_slug}/{topic_slug}"


def _notes_block(
    *,
    source: str,
    model_key: str,
    model_title: str,
    verdict: str,
    dl_comment: str,
    dl_test_data: str,
    extra: str,
) -> str:
    lines = [
        f"[auto:{source}] {timezone.now().isoformat(timespec='seconds')}",
        f"model: {model_title or model_key or '-'}",
        f"verdict: {verdict or '-'}",
    ]
    if dl_comment:
        lines.append(f"dl_comment: {dl_comment.strip()[:2000]}")
    if dl_test_data:
        lines.append(f"dl_test_data: {str(dl_test_data).strip()[:2000]}")
    if extra:
        lines.append(f"extra: {extra.strip()[:2000]}")
    return "\n".join(lines)


def collect_failed_case(
    *,
    code: str,
    source: str,
    statement: str = "",
    dl_node_id=None,
    dl_course_id=None,
    programming_language=None,
    topic_name: str = "",
    model_key: str = "",
    model_title: str = "",
    dl_comment: str = "",
    dl_test_data: str = "",
    verdict: str = "",
    created_by=None,
    parsed_codes: list[int] | None = None,
    labels: list[tuple[int, str]] | None = None,
    extra_notes: str = "",
) -> FindErrorCase | None:
    """Сохранить ошибочную программу в базу «В чём ошибка» (идемпотентно).

    Возвращает созданный/обновлённый ``FindErrorCase`` или ``None``, если
    сохранять нечего (пустой код) или произошла ошибка БД/валидации.
    Исключения наружу не поднимаются: сбор ошибок не должен ломать
    основной сценарий (ответ ИИ / отправку на DL).
    """
    code = (code or "").strip()
    if not code:
        return None

    try:
        lang = _resolve_language(programming_language)
        topic_name = (topic_name or "").strip()
        if not topic_name and isinstance(programming_language, Topic):
            topic_name = getattr(programming_language, "topic_name_ru", "") or ""

        group_ref = _group_ref(source, dl_node_id, lang, topic_name)
        group = FindErrorCaseGroup.objects.filter(source_ref=group_ref).first()
        if group is None:
            group_name = (statement or "").strip().splitlines()[0][:255] if statement.strip() else ""
            if not group_name:
                group_name = f"Авто: {source} DL#{dl_node_id or '-'}"
            defaults = {
                "dataset": "auto",
                "name": group_name,
                "dl_node_id": int(dl_node_id) if dl_node_id else None,
                "dl_course_id": int(dl_course_id) if dl_course_id else None,
                "statement": (statement or "").strip(),
                "statement_source": "auto" if (statement or "").strip() else "",
                "statement_updated_at": timezone.now() if (statement or "").strip() else None,
                "topic_name": topic_name,
            }
            if lang is not None:
                defaults["programming_language"] = lang
            group = FindErrorCaseGroup.objects.create(source_ref=group_ref, **defaults)
        else:
            # Дополняем условие/курс, если раньше их не было (не затираем ручное).
            changed_fields = []
            if (statement or "").strip() and not (group.statement or "").strip():
                group.statement = statement.strip()
                group.statement_source = "auto"
                group.statement_updated_at = timezone.now()
                changed_fields += ["statement", "statement_source", "statement_updated_at"]
            if dl_course_id and not group.dl_course_id:
                group.dl_course_id = int(dl_course_id)
                changed_fields.append("dl_course_id")
            if topic_name and not (group.topic_name or "").strip():
                group.topic_name = topic_name
                changed_fields.append("topic_name")
            if changed_fields:
                group.save(update_fields=changed_fields + ["updated_at"])

        digest = _code_hash(code)
        case_ref = f"{group_ref}/{digest[:16]}"
        notes_add = _notes_block(
            source=source,
            model_key=model_key,
            model_title=model_title,
            verdict=verdict,
            dl_comment=dl_comment,
            dl_test_data=dl_test_data,
            extra=extra_notes,
        )

        case = FindErrorCase.objects.filter(source_ref=case_ref).first()
        created = False
        if case is None:
            short_model = _slug(model_key or model_title or source, limit=24)
            try:
                case = FindErrorCase.objects.create(
                    group=group,
                    name=f"auto_{short_model}_{digest[:8]}",
                    source_ref=case_ref,
                    code=code,
                    status=FindErrorCase.STATUS_DRAFT,
                    source_hash=digest,
                    notes=notes_add,
                    created_by=created_by if getattr(created_by, "pk", None) else None,
                )
                created = True
            except IntegrityError:
                case = FindErrorCase.objects.filter(source_ref=case_ref).first()
        if case is None:
            return None
        if not created:
            existing_notes = (case.notes or "").strip()
            combined = (existing_notes + "\n\n" + notes_add).strip() if existing_notes else notes_add
            while len(combined) > NOTES_MAX_CHARS:
                idx = combined.find("\n\n[auto:")
                if idx == -1:
                    combined = combined[-NOTES_MAX_CHARS:]
                    break
                combined = combined[idx + 2:]
            case.notes = combined
            case.save(update_fields=["notes", "updated_at"])

        # Метки: только если их ещё нет (ручные правки не трогаем).
        if not case.labels.exists():
            label_rows = []
            if labels is not None:
                for code_num, text in labels:
                    try:
                        code_num = int(code_num)
                    except (TypeError, ValueError):
                        continue
                    if code_num in VALID_ERROR_CODES:
                        label_rows.append(FindErrorCaseLabel(
                            case=case, code=code_num, text=(text or ERROR_CATALOG.get(code_num, "")).strip(),
                        ))
            elif parsed_codes:
                for code_num in parsed_codes:
                    if code_num in VALID_ERROR_CODES:
                        label_rows.append(FindErrorCaseLabel(
                            case=case, code=code_num, text=ERROR_CATALOG.get(code_num, ""),
                        ))
            if label_rows:
                FindErrorCaseLabel.objects.bulk_create(label_rows)

        return case
    except Exception:  # noqa: BLE001 — сбор ошибок не должен ломать основной поток
        import logging
        logging.getLogger(__name__).exception(
            "collect_failed_case failed (source=%s, node=%s)", source, dl_node_id,
        )
        return None


def collect_from_find_error(
    *,
    code: str,
    statement: str,
    user=None,
    node_id=None,
    course_id=None,
    programming_language=None,
    topic_name: str = "",
    model_key: str = "",
    model_title: str = "",
    ai_response: str = "",
    parsed_codes: list[int] | None = None,
) -> FindErrorCase | None:
    """Обёртка для режима «В чём ошибка» (consumers.py)."""
    return collect_failed_case(
        code=code,
        source=SOURCE_FIND_ERROR,
        statement=statement,
        dl_node_id=node_id,
        dl_course_id=course_id,
        programming_language=programming_language,
        topic_name=topic_name,
        model_key=model_key,
        model_title=model_title,
        dl_comment="",
        dl_test_data="",
        verdict="",
        created_by=user,
        parsed_codes=parsed_codes,
        extra_notes=(ai_response or "")[:1000],
    )


def collect_from_task_solution(
    solution,
    *,
    course_id=None,
    dl_test_data: str = "",
    extra_notes: str = "",
    queue_id=None,
) -> FindErrorCase | None:
    if solution is None:
        return None
    verdict = getattr(solution, "verdict", "") or ""
    if verdict == "passed":
        return None
    qid = queue_id if queue_id is not None else getattr(solution, "queue_id", None)
    notes = f"queue_id={qid}"
    if extra_notes:
        notes = f"{notes}; {extra_notes}"
    return collect_failed_case(
        code=getattr(solution, "code", "") or "",
        source=SOURCE_SOLVE_DL,
        statement="",
        dl_node_id=getattr(solution, "task_node_id", None),
        dl_course_id=course_id or getattr(solution, "course_id", None),
        programming_language=getattr(solution, "programming_language_id", None),
        topic_name=getattr(solution, "topic_name", "") or "",
        model_key=getattr(solution, "model_key", "") or "",
        model_title=getattr(solution, "model_title", "") or "",
        dl_comment=getattr(solution, "dl_comment", "") or "",
        dl_test_data=dl_test_data or "",
        verdict=verdict,
        created_by=getattr(solution, "created_by", None),
        extra_notes=notes,
    )


def collect_from_arm_result(result, *, task=None, course_id=None) -> FindErrorCase | None:
    """Обёртка для пакетного ARM-прогона (AIModelTestResult)."""
    if result is None:
        return None
    if getattr(result, "verdict", "") == "solved":
        return None
    code = getattr(result, "code", "") or ""
    if not code:
        return None
    statement = getattr(task, "statement", "") or ""
    node_id = getattr(task, "node_id", None)
    topic_name = ""
    lang = None
    if task is not None:
        topic = getattr(task, "topic", None)
        topic_name = getattr(topic, "topic_name_ru", "") or ""
        lang = getattr(task, "programming_language", None) or getattr(
            task, "programming_language_id", None
        )
    return collect_failed_case(
        code=code,
        source=SOURCE_ARM_BATCH,
        statement=statement,
        dl_node_id=node_id,
        dl_course_id=course_id,
        programming_language=lang,
        topic_name=topic_name,
        model_key=getattr(result, "model_key", "") or "",
        model_title=getattr(result, "model_title", "") or "",
        dl_comment=getattr(result, "dl_comment", "") or "",
        dl_test_data=getattr(result, "dl_test_data", "") or "",
        verdict=getattr(result, "verdict", "") or "",
        created_by=None,
        extra_notes=(
            f"run={getattr(result, 'run_id', None) or getattr(getattr(result, 'run', None), 'run_id', '')}; "
            f"queue_id={getattr(result, 'dl_queue_id', None)}"
        ),
    )

def collect_from_dl_api(
    *,
    session_id: str,
    node_id: int,
    course_id: int | None = None,
    created_by=None,
) -> int:
    """Автосбор ошибочных решений по задаче через DL API (п.5 ТЗ).

    Использует ``dl_api_client.fetch_task_failed_solutions``. Пока эндпоинт
    на стороне DL не реализован, функция безопасно вернёт 0. Когда API
    появится — начнёт сохранять кейсы автоматически.

    Возвращает количество сохранённых/обновлённых кейсов.
    """
    from ai.integrations.dl_api_client import (
        DL_VERDICT_SOLVED,
        dl_verdict_from_comment,
        fetch_task_failed_solutions,
    )
    from ai.models import Task

    solutions = fetch_task_failed_solutions(session_id, node_id, course_id=course_id)
    if not solutions:
        return 0

    task = Task.objects.filter(node_id=node_id).select_related(
        "programming_language", "topic"
    ).first()
    statement = getattr(task, "statement", "") or ""
    lang = getattr(task, "programming_language", None) or getattr(
        task, "programming_language_id", None
    )
    topic_name = ""
    if task is not None and getattr(task, "topic", None) is not None:
        topic_name = getattr(task.topic, "topic_name_ru", "") or ""

    saved = 0
    for item in solutions:
        code = (item.get("code") or "").strip()
        if not code:
            continue
        comment = str(item.get("comment") or "").strip()
        if comment and dl_verdict_from_comment(comment) == DL_VERDICT_SOLVED:
            continue
        # Если isFinished явно False/0 — проверка ещё идёт, пропускаем.
        if item.get("isFinished") is False or item.get("isFinished") == 0:
            continue

        user_id = item.get("userId")
        user_name = item.get("userName") or ""
        extra = f"dl_user_id={user_id}; dl_user_name={user_name}; queue_id={item.get('queueId')}"

        case = collect_failed_case(
            code=code,
            source=SOURCE_DL_API,
            statement=statement,
            dl_node_id=node_id,
            dl_course_id=course_id,
            programming_language=lang,
            topic_name=topic_name,
            model_key="",
            model_title=user_name or f"dl_user_{user_id or 'unknown'}",
            dl_comment=comment,
            dl_test_data="",
            verdict="failed",
            created_by=created_by,
            extra_notes=extra,
        )
        if case is not None:
            saved += 1
    return saved