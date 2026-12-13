"""Каталог ошибок режима «В чём ошибка?» — единственный источник кодов.

Коды взяты из ``error.txt`` датасета «Одномерный массив»: 1–18 и 20–22
(кода 19 в каталоге нет). Каталог не хранится в БД: миграция не нужна,
подписи меняются вместе с кодом, а метки кейсов ссылаются на код числом.

Служебный суффикс ``build_eval_suffix()`` дописывает «Пакетный поиск ошибок» —
в production-промпт он НЕ входит: студент видит только человеческий разбор.
"""

from __future__ import annotations

from django.core.cache import cache

# Код → короткая подпись для UI и служебной инструкции. Формулировки — по
# ``error.txt``, сокращённые до одной строки.
ERROR_CATALOG: dict[int, str] = {
    1: "неверное условие цикла: обрабатывается не n элементов",
    2: "массив объявлен с модификатором __in",
    3: "переменная не инициализирована перед использованием",
    4: "неверный размер в __bits (например, 1 бит вместо 8)",
    5: "в while нет изменения условия (i++) — бесконечный цикл",
    6: "цепочка else if вместо независимой проверки каждого элемента",
    7: "для выходной переменной использован += вместо =",
    8: "массиву присвоены начальные значения при объявлении",
    9: "неверный размер массива (не n байт)",
    10: "используется весь массив вместо отдельного элемента b[i]",
    11: "неверный оператор сравнения в if",
    12: "неверная реализация break",
    13: "выходная переменная обнулена — ответ всегда 0",
    14: "лишний if/else",
    15: "символьная константа вместо числовой",
    16: "имена переменных не совпадают с условием",
    17: "отсутствует модификатор __bits",
    18: "unsigned использован там, где нужен int",
    20: "переменные объявлены внутри main, а не глобально",
    21: "неверная формула/реализация результата",
    22: "в задаче отсутствует массив",
}

# Базовые коды (до расширений из датасетов). Для проверок «код допустим»
# используйте valid_error_codes(): она учитывает FindErrorCode.
VALID_ERROR_CODES: frozenset[int] = frozenset(ERROR_CATALOG)

# Кэш объединённого каталога: статика + FindErrorCode. Короткий TTL, чтобы
# worker подхватывал дополнения из web-процесса; add_error_code сбрасывает
# ключ немедленно.
CATALOG_CACHE_KEY = "ai:find_error_catalog:merged"
CATALOG_CACHE_TTL = 300

# Метка «ошибок нет» в служебной строке.
NO_CODES_TOKEN = "—"


def get_error_catalog() -> dict[int, str]:
    """Статический каталог + дополнительные коды из БД."""
    cached = cache.get(CATALOG_CACHE_KEY)
    if cached is not None:
        return cached
    merged = dict(ERROR_CATALOG)
    try:
        from ..models import FindErrorCode

        merged.update(
            FindErrorCode.objects.values_list("code", "label")
        )
    except Exception:  # noqa: BLE001 — каталог не должен ронять страницу
        # Например, до применения миграции или при недоступной БД.
        pass
    cache.set(CATALOG_CACHE_KEY, merged, CATALOG_CACHE_TTL)
    return merged


def valid_error_codes() -> frozenset[int]:
    return frozenset(get_error_catalog())


def add_error_code(code: int, label: str) -> bool:
    """Добавить код вне статического каталога (True — создан новый).

    Используется импортом ``error_N.txt``: описание берётся из файла, чтобы
    новый номер сразу участвовал в метриках и инструкции ``КОДЫ:``.
    """
    try:
        code = int(code)
    except (TypeError, ValueError):
        return False
    from ..models import FindErrorCode

    text = (label or "").strip()[:512]
    existing = FindErrorCode.objects.filter(code=code).first()
    if existing is not None:
        # Не перетираем описание, уже отредактированное в админке.
        if text and not existing.label:
            existing.label = text
            existing.save(update_fields=["label", "updated_at"])
        return False
    FindErrorCode.objects.create(code=code, label=text)
    cache.delete(CATALOG_CACHE_KEY)
    return True


def build_eval_suffix() -> str:
    """Служебная инструкция лаборатории: просит последнюю строку ``КОДЫ: …``.

    Добавляется ТОЛЬКО в лаборатории промптов (после production-сообщения),
    чтобы метрики считались детерминированно. В промпт студента не входит.
    """
    catalog = get_error_catalog()
    catalog_lines = "\n".join(
        f"{code}. {catalog[code]}" for code in sorted(catalog)
    )
    return (
        "СЛУЖЕБНАЯ ИНСТРУКЦИЯ (только для автоматической проверки, "
        "студент её не увидит).\n"
        "В самом конце ответа добавь ровно одну строку с кодами найденных "
        "ошибок из каталога:\n"
        "КОДЫ: 3, 17\n"
        "Коды перечисляй через запятую, по возрастанию, без слова error_. "
        f"Если ошибок нет — напиши: КОДЫ: {NO_CODES_TOKEN}\n"
        "Строка КОДЫ должна быть последней строкой ответа и не заменяет "
        "человеческий разбор — сначала разбор, потом строка.\n"
        "Каталог кодов:\n"
        f"{catalog_lines}"
    )
