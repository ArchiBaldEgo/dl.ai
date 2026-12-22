"""Сборка сообщения и разбор ответа фиксера режима «В чём ошибка?».

Фиксер — отдельная ступень после детектора. Он получает условие, исходный
код и ТОЛЬКО список ошибок, который назвал детектор (или эталонные метки в
oracle-режиме), и возвращает минимально исправленный код. Правильная
программа детектору может подаваться, но фиксеру — никогда: иначе он просто
скопирует эталон, и проверка «помог ли промпт» потеряет смысл.
"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

from django.conf import settings

from .find_error_catalog import get_error_catalog

DEFAULT_REPAIR_PROMPT_FILE = "docs/prompts/find_error_repair_cmpa.ru.txt"

_CODES_LINE_RE = re.compile(r"^\s*коды\s*:.*$", re.IGNORECASE | re.MULTILINE)


def _code_fence(file_extension: str) -> str:
    """Язык ```-фенса для кода кейса."""
    ext = (file_extension or "").strip().lower()
    if ext == ".mpc":
        return "cmpa"
    if ext in (".i86", ".asm"):
        return "asm"
    return ext.lstrip(".") or ""


@lru_cache(maxsize=8)
def load_repair_prompt(file_extension: str = ".mpc") -> str:
    """Текст инструкции фиксера для языка кейса.

    Для C-MPA — канонический ``docs/prompts/find_error_repair_cmpa.ru.txt``.
    Для остальных языков (ассемблер и т. п.) — общий фолбэк без упоминания
    C-MPA; правила конкретного языка добавляет ``build_repair_message``.
    """
    ext = (file_extension or "").strip().lower()
    if ext == ".mpc":
        path = Path(settings.BASE_DIR) / DEFAULT_REPAIR_PROMPT_FILE
        try:
            text = path.read_text(encoding="utf-8").strip()
        except OSError:
            text = ""
        return text or (
            "Исправь только перечисленные ошибки в программе на C-MPA. "
            "Не переписывай программу и не добавляй новых правок. "
            "Верни только код в блоке CODE."
        )
    return (
        "Исправь только перечисленные ошибки в программе. "
        "Не переписывай программу и не добавляй новых правок. "
        "Верни только код в блоке CODE."
    )


def catalog_text(codes) -> str:
    """Строки каталога только для перечисленных кодов."""
    catalog = get_error_catalog()
    lines = []
    for code in sorted({int(value) for value in codes or ()}):
        label = catalog.get(code)
        if label:
            lines.append(f"{code}. {label}")
    return "\n".join(lines)


def detector_error_text(raw_response: str, codes) -> str:
    """Человеческий разбор детектора без служебной строки ``КОДЫ:``."""
    text = _CODES_LINE_RE.sub("", raw_response or "").strip()
    parts = []
    if text:
        parts.append(text)
    catalog = catalog_text(codes)
    if catalog:
        parts.append("Коды из каталога:\n" + catalog)
    return "\n\n".join(parts) if parts else "Детектор не привёл пояснений."


def labels_error_text(labels) -> str:
    """Текст ошибок из эталонных меток (oracle-режим)."""
    catalog = get_error_catalog()
    parts = []
    for label in labels or ():
        code = getattr(label, "code", None)
        text = (getattr(label, "text", "") or "").strip()
        if code and text:
            parts.append(f"error_{code}: {text}")
        elif code:
            parts.append(f"error_{code}: {catalog.get(code, '')}".rstrip())
    if not parts:
        return "Эталонных ошибок нет."
    catalog = catalog_text(
        getattr(label, "code", None) for label in labels or () if getattr(label, "code", None)
    )
    if catalog:
        parts.append("Коды из каталога:\n" + catalog)
    return "\n".join(parts)


def build_repair_message(
    *,
    statement: str,
    code: str,
    errors_text: str,
    dl_feedback: str = "",
    file_extension: str = ".mpc",
    language_name: str = "",
) -> str:
    """Сообщение фиксеру: условие + код + список ошибок (+ обратная связь DL).

    ``file_extension``/``language_name`` — язык кейса. Для не-C-MPA (например,
    ассемблера) вместо C-MPA-промпта подставляется общий фолбэк и требования
    курса из ``language_requirements`` (только инструкции 8086, массивы на 100).
    """
    ext = (file_extension or "").strip().lower()
    fence = _code_fence(ext)
    prompt = load_repair_prompt(ext or ".mpc")
    if language_name and ext not in ("", ".mpc"):
        prompt = f"{prompt}\n\nЯзык программы: {language_name}."
    parts = [prompt]
    if ext not in ("", ".mpc"):
        from .language_requirements import language_requirements

        requirements = language_requirements(
            file_extension=ext, ui_suffix="ru",
        )
        if requirements:
            parts.append(requirements)
    parts.append("Условие задачи:\n" + (statement or "(условие не передано)"))
    parts.append(
        "Ошибочная программа:\n"
        f"```{fence}\n" + (code or "").rstrip() + "\n```"
    )
    parts.append("Ошибки, которые нужно исправить:\n" + (errors_text or "—"))
    if dl_feedback:
        parts.append(
            "Предыдущая попытка не прошла тестирование. Что сообщил DL:\n"
            + dl_feedback
            + "\nИсправь код с учётом этого сообщения, не добавляя новых ошибок "
              "сверх исходного списка."
        )
    parts.append("Верни только исправленный код в блоке CODE.")
    return "\n\n".join(parts)


def extract_fixed_code(response_text: str, file_extension: str = ".mpc") -> str:
    """Извлечь код из ответа фиксера тем же карвером, что и ARM."""
    from ai.runners.arm_runner import _extract_code_from_response

    return (_extract_code_from_response(response_text or "", file_extension) or "").strip()


def is_noop(original: str, fixed: str) -> bool:
    """Код не изменился (с точностью до пробелов/переводов строк)."""
    def norm(value: str) -> str:
        return re.sub(r"\s+", " ", (value or "").strip())

    return norm(original) == norm(fixed)
