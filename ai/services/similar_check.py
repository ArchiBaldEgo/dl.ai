"""Поиск ответов DL.AI, похожих на проверяемое решение из протокола DL.

Идея: в журнале ``AIRequestLog`` уже лежат ответы моделей с временем, задачей
(``task_node_id``) и автором (``external_user_id``/логин/ФИО). Проверяемое
решение приходит из DL вместе с контекстом сдачи, поэтому кандидатов можно
искать точно, а не только «по окну времени и фамилии»:

1. точные ключи — та же задача DL и тот же пользователь, окно пошире
   (ответ могли получить заранее и вставить позже);
2. окно ±N минут вокруг сдачи без фильтра по автору — на случай чужого
   аккаунта или свободного чата без выбора задачи;
3. сравнение самого кода (а не имён): точное совпадение, вхождение,
   Jaccard по 5-граммам токенов и структурное совпадение с переименованными
   переменными.

Модуль только читает журнал и ничего не пишет; результаты хранит сторона DL
(таблица CheckAiSimilar).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone as dt_timezone

from django.db.models import Q
from django.utils import timezone

from ..models import AIRequestLog
from . import code_carver
from .solution_cache import CACHE_SERVE_LOG_MESSAGE

# Минимальное совпадение, которое имеет смысл показывать преподавателю.
MIN_PERCENT = 50.0
# Совпадение, при котором решение не отправляется в Pangram: код почти наверняка
# пришёл из сохранённого ответа DL.AI, а не написан заново.
SIMILAR_CONFIRM_PERCENT = 70.0
# Сколько кандидатов просматривать в каждом проходе (защита от тяжёлых запросов).
MAX_CANDIDATES = 200
# Ответ журнала обрезан до 5000 символов, решение — до 5 МиБ; для сравнения
# больше 200k символов не нужно (реальные решения на порядки короче).
MAX_COMPARE_CHARS = 200_000
SHINGLE_SIZE = 5
# Кодороче этого вхождением не считается: случайное совпадение строки.
MIN_CONTAINMENT_CHARS = 80
SIMILAR_WINDOW_MINUTES = 20
# Насколько широко искать по точным ключам (задача + пользователь).
WIDE_DAYS = 3
WIDE_HOURS_AFTER = 1

# Режимы, в которых журнал хранит ответ модели. ``testing`` — это лог отправки
# кода на тестирование (там комментарий DL, а не ответ), его не сравниваем.
ANSWER_MODES = (
    AIRequestLog.MODE_CHAT,
    AIRequestLog.MODE_SOLVE,
    AIRequestLog.MODE_FIND_ERROR,
    AIRequestLog.MODE_ARM,
    AIRequestLog.MODE_BATCH_SOLVE,
    AIRequestLog.MODE_PROMPT_DEBUG,
)


@dataclass(frozen=True)
class Match:
    """Одно похожее сохранённое решение DL.AI."""

    log_id: int
    percent: float
    kind: str
    sent_at: datetime
    delta_seconds: int | None
    author: str
    username: str
    model: str
    mode: str
    task_node_id: int | None
    same_task: bool
    same_user: bool

    def as_dict(self):
        return {
            "log_id": self.log_id,
            "percent": self.percent,
            "kind": self.kind,
            "sent_at": self.sent_at.isoformat(),
            "delta_seconds": self.delta_seconds,
            "author": self.author,
            "username": self.username,
            "model": self.model,
            "mode": self.mode,
            "task_node_id": self.task_node_id,
            "same_task": self.same_task,
            "same_user": self.same_user,
        }


_BATCH_UID_RE = re.compile(r"uid=(\d+)", re.IGNORECASE)


def batch_user_id(path):
    """ID студента из имени файла пакета (``uid=123``); иначе пустая строка.

    Время сдачи в архиве не передаётся, поэтому пакетная проверка может
    сверить код только по этому ID.
    """
    match = _BATCH_UID_RE.search(path or "")
    return match.group(1) if match else ""


def similar_fields(matches):
    """Лучшее совпадение плоскими полями для протокола DL и полный список для API."""
    fields = {"similar_count": len(matches), "matches": [match.as_dict() for match in matches]}
    if matches:
        best = matches[0].as_dict()
        fields.update({
            "similar_log_id": best["log_id"],
            "similar_percent": best["percent"],
            "similar_kind": best["kind"],
            "similar_author": best["author"],
            "similar_delta_seconds": best["delta_seconds"],
            "similar_model": best["model"],
            "similar_mode": best["mode"],
        })
    return fields


# Идентификатор — одно слово; snake_case не должен распадаться на части.
_TOKEN_RE = re.compile(r"[A-Za-zА-Яа-яЁё_]\w*|\d+|[^\sA-Za-zА-Яа-яЁё_0-9]")
# Огороженный блок ответа модели (```lang … ```).
_FENCED_BLOCK_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)

# Ключевые слова оставляем в структуре: иначе от программы останутся только
# скобки и числа, и «структурное совпадение» перестанет что-либо значить.
_KEYWORDS = frozenset({
    # C / C++ / Java / C-МПА
    "if", "else", "for", "while", "do", "switch", "case", "default", "break",
    "continue", "return", "goto", "int", "char", "float", "double", "long",
    "short", "void", "struct", "union", "enum", "typedef", "static", "const",
    "unsigned", "signed", "sizeof", "main", "include", "define", "class",
    "public", "private", "protected", "new", "delete", "true", "false",
    "null", "nullptr", "bool", "byte", "word", "dword", "ptr", "offset",
    "__in", "__out", "__bits",
    # Pascal
    "begin", "end", "program", "procedure", "function", "var", "const",
    "type", "record", "array", "of", "then", "to", "downto", "repeat",
    "until", "with", "uses", "unit", "interface", "implementation", "div",
    "mod", "shl", "shr", "nil", "and", "or", "not", "xor", "readln",
    "writeln", "write", "read",
    # Python
    "def", "elif", "try", "except", "finally", "with", "as", "import",
    "from", "raise", "yield", "assert", "lambda", "global", "nonlocal",
    "pass", "in", "is", "None", "True", "False", "async", "await",
    # i8086
    "mov", "add", "sub", "inc", "dec", "mul", "imul", "div", "idiv", "cmp",
    "jmp", "je", "jne", "jz", "jnz", "jg", "jge", "jl", "jle", "ja", "jae",
    "jb", "jbe", "call", "ret", "push", "pop", "lea", "xor", "test", "shl",
    "shr", "dw", "db", "dup", "segment", "ends", "assume", "org",
})


def extract_code(text):
    """Достать код из ответа модели: think-блоки и оградки уже снимает карвер."""
    if not text:
        return ""
    if code_carver.has_mpa_markers(text):
        code = code_carver.extract_mpa_c(text)
        if code:
            return code
    if code_carver.has_asm_markers(text):
        code = code_carver.extract_asm_i86(text)
        if code:
            return code
    # Язык без структурного экстрактора (например, Pascal): берём самый большой
    # огороженный блок, иначе проза вокруг кода разбавляет совпадение.
    fenced = _FENCED_BLOCK_RE.findall(text)
    if fenced:
        return max(fenced, key=len)
    return code_carver.strip_code_fence_lines(text)


def normalize(text):
    """Код без различий в пробелах и переводах строк."""
    return " ".join(extract_code(text).split())[:MAX_COMPARE_CHARS]


def tokens(text):
    return _TOKEN_RE.findall(text)


def structure_tokens(items):
    """Идентификаторы заменены на ``_``: ловит копию с переименованными именами."""
    return [
        "_" if item[0].isalpha() and item.lower() not in _KEYWORDS else item
        for item in items
    ]


def _shingles(items, size=SHINGLE_SIZE):
    if not items:
        return set()
    if len(items) < size:
        return {tuple(items)}
    return {tuple(items[i:i + size]) for i in range(len(items) - size + 1)}


def _jaccard(left, right):
    if not left or not right:
        return 0.0
    return len(left & right) / len(left | right)


def compare(submitted_text, answer_text):
    """Насколько ответ похож на решение: ``(процент, вид совпадения)``.

    ``kind``: ``exact`` — код совпал точно; ``contains`` — код одной стороны
    целиком входит в другую (типичная вставка); ``copy`` — совпадение по
    токенам; ``structure`` — совпала структура при других именах.
    """
    submitted = normalize(submitted_text)
    submitted_tokens = tokens(submitted)
    return _score(submitted, submitted_tokens, structure_tokens(submitted_tokens), answer_text)


def _score(submitted, submitted_tokens, submitted_structure, answer_text):
    """Та же оценка, но нормализованное решение считается один раз на запрос."""
    answer = normalize(answer_text)
    if not submitted or not answer:
        return 0.0, ""
    if submitted == answer:
        return 100.0, "exact"

    best, kind = 0.0, ""
    short, long = (submitted, answer) if len(submitted) <= len(answer) else (answer, submitted)
    if len(short) >= MIN_CONTAINMENT_CHARS and short in long:
        # 99, а не 100: точное совпадение должно оставаться отличимым.
        best, kind = min(100.0 * len(short) / len(long), 99.0), "contains"

    answer_tokens = tokens(answer)
    percent = 100.0 * _jaccard(
        _shingles(submitted_tokens), _shingles(answer_tokens),
    )
    if percent > best:
        best, kind = percent, "copy"

    answer_structure = structure_tokens(answer_tokens)
    if submitted_structure == answer_structure:
        percent = 100.0
    else:
        percent = 100.0 * _jaccard(
            _shingles(submitted_structure), _shingles(answer_structure),
        )
    if percent > best:
        best, kind = percent, "structure"

    return round(best, 1), kind


def _candidates(*, task_node_id, user_id, submitted_at, window_minutes, window_after_minutes):
    """Записи журнала, которые стоит сравнить: точные ключи + окно времени."""
    base = AIRequestLog.objects.filter(
        status=AIRequestLog.STATUS_SUCCESS,
        mode__in=ANSWER_MODES,
    ).exclude(message=CACHE_SERVE_LOG_MESSAGE).exclude(response_text="")

    identity = Q()
    if task_node_id:
        identity |= Q(task_node_id=task_node_id)
    if user_id:
        identity |= Q(external_user_id=user_id)
        identity |= Q(username__iexact=user_id)

    found = {}
    if identity:
        if submitted_at is not None:
            exact_range = Q(
                sent_at__range=(
                    submitted_at - timedelta(days=WIDE_DAYS),
                    submitted_at + timedelta(hours=WIDE_HOURS_AFTER),
                ),
            )
        else:
            # Без времени сдачи не сканируем всю историю: последние 30 дней.
            exact_range = Q(sent_at__gte=timezone.now() - timedelta(days=30))
        query = base.filter(identity & exact_range).order_by("-sent_at")
        for log in query.only(*_FIELDS)[:MAX_CANDIDATES]:
            found[log.pk] = log

    if submitted_at is not None:
        window = Q(
            sent_at__range=(
                submitted_at - timedelta(minutes=window_minutes),
                submitted_at + timedelta(minutes=window_after_minutes),
            ),
        )
        query = base.filter(window).order_by("-sent_at")
        for log in query.only(*_FIELDS)[:MAX_CANDIDATES]:
            found.setdefault(log.pk, log)

    return list(found.values())


_FIELDS = (
    "pk", "sent_at", "mode", "username", "user_full_name", "external_user_id",
    "task_node_id", "response_text", "model_names",
)


def _match(log, percent, kind, submitted_at, task_node_id, user_id):
    delta = None
    if submitted_at is not None:
        delta = int(round((log.sent_at - submitted_at).total_seconds()))
    same_task = bool(
        task_node_id and log.task_node_id and log.task_node_id == task_node_id
    )
    same_user = bool(
        user_id and (
            (log.external_user_id or "") == user_id
            or (log.username or "").casefold() == user_id.casefold()
        )
    )
    model = (log.model_names or [""])[0] if log.model_names else ""
    return Match(
        log_id=log.pk,
        percent=percent,
        kind=kind,
        sent_at=log.sent_at,
        delta_seconds=delta,
        author=(log.user_full_name or log.username or log.external_user_id or "DL"),
        username=log.username or "",
        model=str(model or ""),
        mode=log.mode or "",
        task_node_id=log.task_node_id,
        same_task=same_task,
        same_user=same_user,
    )


def find_matches(*, text, task_node_id=None, user_id="", submitted_at=None,
                 window_minutes=SIMILAR_WINDOW_MINUTES, window_after_minutes=None, limit=5):
    """Похожие сохранённые ответы DL.AI, самые близкие по коду и по времени.

    ``submitted_at`` — aware datetime сдачи (наивное значение считается UTC).
    ``window_after_minutes`` переопределяет верхнюю границу общего окна.
    Возвращает список ``Match`` (не больше ``limit``), пустой, если похожего
    ничего нет.
    """
    if submitted_at is not None and timezone.is_naive(submitted_at):
        submitted_at = submitted_at.replace(tzinfo=dt_timezone.utc)

    submitted = normalize(text)
    if not submitted:
        return []
    submitted_tokens = tokens(submitted)
    submitted_structure = structure_tokens(submitted_tokens)

    user_id = str(user_id or "").strip()
    window_minutes = max(1, min(int(window_minutes or SIMILAR_WINDOW_MINUTES), 24 * 60))
    candidates = _candidates(
        task_node_id=task_node_id,
        user_id=user_id,
        submitted_at=submitted_at,
        window_minutes=window_minutes,
        window_after_minutes=window_minutes if window_after_minutes is None else window_after_minutes,
    )

    matches = []
    for log in candidates:
        percent, kind = _score(submitted, submitted_tokens, submitted_structure, log.response_text)
        if percent < MIN_PERCENT:
            continue
        matches.append(_match(
            log, percent, kind, submitted_at, task_node_id, user_id,
        ))

    matches.sort(key=lambda item: (-item.percent, abs(item.delta_seconds or 0)))
    return matches[:max(1, int(limit or 1))]
