"""LLM-перевод локализованных полей промптов/тем (RU/EN/FR).

Единый владелец перевода промптов: админка (фоновая очередь
``PromptTranslationTask``), массовые действия и команда ``translate_prompts``.
Перевод идёт через зарегистрированный хендлер модели (``registry.handler``),
плейсхолдеры ``{...}``, fenced-блоки ```/~~~ и инлайн-код защищаются
сентинелами ``@@PH<n>@@`` и восстанавливаются после ответа модели.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import uuid

from asgiref.sync import async_to_sync
from django.core.exceptions import ValidationError
from django.core.management.base import CommandError
from django.db import transaction
from django.utils import timezone

from ai.model_clients import registry

logger = logging.getLogger(__name__)

LANG_LABELS = {
    "ru": "Russian",
    "en": "English",
    "fr": "Français",
}

LANG_SUFFIXES = ("ru", "en", "fr")

# (object_type, model, field bases) — имена полей без языкового суффикса.
OBJECT_SPECS = {
    "prompt": ("prompt_name", "prompt_text"),
    "shared_prompt": ("prompt_name", "prompt_text"),
    "topic": ("topic_name",),
}

_OBJECT_MODEL_NAMES = {
    "prompt": "Prompt",
    "shared_prompt": "SharedPrompt",
    "topic": "Topic",
}

_NAME_MAX_LENGTH = 255

# Плейсхолдеры вида {language}/{язык}/{topic}/... — сохраняем дословно.
_PLACEHOLDER_RE = re.compile(r"\{[^{}\n]+\}")
_FENCED_RE = re.compile(r"(^[ \t]*(?:```|~~~)[^\n]*\n.*?^[ \t]*(?:```|~~~)[ \t]*$)", re.MULTILINE | re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`[^`\n]+`")

_ERROR_PATTERNS = (
    "ошибка api", "код 429", "код 410", "timeout connecting",
    "rate limit", "unauthorized", "недоступен",
)

_PREFIX_RE = re.compile(
    r"^\s*(?:перевод|translation|traduction|вот перевод|here is the translation)\s*:\s*",
    re.IGNORECASE,
)


def translate_model_key() -> str:
    return (os.getenv("PROMPT_TRANSLATE_MODEL") or "DeepSeek_V3_1").strip()


def _extract_text(result):
    if isinstance(result, tuple):
        if result and result[0] is not None:
            return str(result[0]).strip()
        return ""
    if result is None:
        return ""
    return str(result).strip()


def _protect_segments(text: str):
    """Заменить защищаемые фрагменты на сентинелы ``@@PH<n>@@``."""
    sentinels: list[str] = []
    spans: list[tuple[int, int]] = []

    def collect(pattern):
        for match in pattern.finditer(text):
            start, end = match.span()
            if any(not (end <= a or start >= b) for a, b in spans):
                continue
            spans.append((start, end))

    # Fenced-блоки раньше инлайн-кода (``` содержит обратные кавычки),
    # плейсхолдеры — в оставшемся тексте.
    collect(_FENCED_RE)
    collect(_INLINE_CODE_RE)
    collect(_PLACEHOLDER_RE)
    if not spans:
        return text, sentinels
    spans.sort()
    out = []
    pos = 0
    for start, end in spans:
        if start < pos:
            continue
        out.append(text[pos:start])
        index = len(sentinels)
        sentinels.append(text[start:end])
        out.append(f"@@PH{index}@@")
        pos = end
    out.append(text[pos:])
    return "".join(out), sentinels


def _restore_segments(text: str, sentinels: list[str]) -> str:
    for index, original in enumerate(sentinels):
        marker = f"@@PH{index}@@"
        if not re.search(re.escape(marker), text, flags=re.IGNORECASE):
            raise RuntimeError(
                f"Model dropped protected fragment #{index} during translation"
            )
        text = re.sub(re.escape(marker), lambda _m, value=original: value, text, flags=re.IGNORECASE)
    return text


def _strip_think(text: str) -> str:
    try:
        from ai.services.code_carver import _strip_think_blocks

        text = _strip_think_blocks(text)
    except Exception:  # noqa: BLE001 — очистка не должна ронять перевод
        pass
    return re.sub(r"</?think>", "", text or "", flags=re.IGNORECASE)


def _clean_translation(text: str, *, is_name: bool = False) -> str:
    text = _strip_think(text).strip()
    # Модель иногда оборачивает весь ответ в фенс (если исходник был без него).
    if text.startswith("```") and text.endswith("```") and text.count("```") == 2:
        lines = text.split("\n")
        if len(lines) >= 3:
            text = "\n".join(lines[1:-1]).strip()
    text = _PREFIX_RE.sub("", text).strip()
    if len(text) >= 2:
        for left, right in (('"', '"'), ("'", "'"), ("«", "»"), ("“", "”"), ("„", "“")):
            if text.startswith(left) and text.endswith(right):
                text = text[1:-1].strip()
                break
    low = text.lower()
    if not text or any(pattern in low for pattern in _ERROR_PATTERNS):
        raise RuntimeError("Model returned an empty or invalid translation")
    if is_name:
        text = text[:_NAME_MAX_LENGTH]
    return text


def translate_text(
    text: str,
    source_lang: str,
    target_lang: str,
    *,
    model_key: str | None = None,
    conv_id: str | None = None,
    is_name: bool = False,
    handler_lookup=None,
) -> str:
    """Перевести ``text`` с ``source_lang`` на ``target_lang`` через LLM.

    ``source_lang``/``target_lang`` — суффиксы ru/en/fr.
    """
    if source_lang not in LANG_LABELS or target_lang not in LANG_LABELS:
        raise ValueError(f"Unsupported language: {source_lang!r} -> {target_lang!r}")
    model_key = model_key or translate_model_key()
    lookup = handler_lookup or registry.handler
    handler = lookup(model_key)
    if not handler:
        raise CommandError(f"Model '{model_key}' is not registered")

    protected, sentinels = _protect_segments(text)
    instruction = (
        f"Translate the following text from {LANG_LABELS[source_lang]} to "
        f"{LANG_LABELS[target_lang]}. Output ONLY the translation — no "
        "explanations, no quotes and no prefixes like 'Translation:'. Keep all "
        "markers like @@PH<n>@@ unchanged and in the same places. If the text "
        "is already in the target language, return it unchanged."
        "\n\nТекст:\n"
    )
    result = async_to_sync(handler)(
        instruction + protected,
        conv_id or f"translate-{model_key}-{uuid.uuid4().hex[:8]}",
    )
    translated = _extract_text(result)
    if not translated:
        raise RuntimeError("Model returned an empty translation")
    return _clean_translation(
        _restore_segments(translated, sentinels), is_name=is_name,
    )


def compute_source_hash(obj, object_type: str, source_lang: str) -> str:
    digest = hashlib.sha256()
    digest.update(source_lang.encode("utf-8"))
    for base in OBJECT_SPECS[object_type]:
        value = getattr(obj, f"{base}_{source_lang}", "") or ""
        digest.update(b"\x00")
        digest.update(str(value).encode("utf-8"))
    return digest.hexdigest()


def _model_for(object_type: str):
    from ai.models import Prompt, SharedPrompt, Topic

    mapping = {
        "prompt": Prompt,
        "shared_prompt": SharedPrompt,
        "topic": Topic,
    }
    return mapping[object_type]


def detect_source_language(obj, object_type: str, changed_fields=None) -> str:
    """Язык-источник: по изменённым полям, иначе RU → EN → FR."""
    bases = OBJECT_SPECS[object_type]
    if changed_fields:
        changed_langs = []
        for base in bases:
            for lang in LANG_SUFFIXES:
                field = f"{base}_{lang}"
                if field in changed_fields and lang not in changed_langs:
                    changed_langs.append(lang)
        for lang in changed_langs:
            if any(
                (getattr(obj, f"{base}_{lang}", "") or "").strip()
                for base in bases
            ):
                return lang
    for lang in LANG_SUFFIXES:
        if any(
            (getattr(obj, f"{base}_{lang}", "") or "").strip()
            for base in bases
        ):
            return lang
    return "ru"


def schedule_translation(obj, object_type: str, source_lang: str | None = None,
                         *, changed_fields=None):
    """Поставить фоновый перевод остальных 2 языков для объекта."""
    from ai.models import PromptTranslationTask

    bases = OBJECT_SPECS[object_type]
    if source_lang is None:
        source_lang = detect_source_language(obj, object_type, changed_fields)
    source_values = {
        base: (getattr(obj, f"{base}_{source_lang}", "") or "")
        for base in bases
    }
    if not any(value.strip() for value in source_values.values()):
        return None
    targets = [lang for lang in LANG_SUFFIXES if lang != source_lang]

    PromptTranslationTask.objects.filter(
        object_type=object_type,
        object_id=obj.pk,
        status__in=[
            PromptTranslationTask.STATUS_PENDING,
            PromptTranslationTask.STATUS_RUNNING,
        ],
    ).update(status=PromptTranslationTask.STATUS_CANCELLED)

    return PromptTranslationTask.objects.create(
        object_type=object_type,
        object_id=obj.pk,
        source_lang=source_lang,
        targets=targets,
        source_hash=compute_source_hash(obj, object_type, source_lang),
        status=PromptTranslationTask.STATUS_PENDING,
    )


def process_next_translation_task() -> bool:
    """Обработать одну pending-задачу. True — была задача (успех/ошибка)."""
    from ai.models import PromptTranslationTask
    from ai.services.cache_epochs import bump_epoch

    with transaction.atomic():
        task = (
            PromptTranslationTask.objects
            .select_for_update(skip_locked=True)
            .filter(status=PromptTranslationTask.STATUS_PENDING)
            .order_by("id")
            .first()
        )
        if task is None:
            return False
        task.status = PromptTranslationTask.STATUS_RUNNING
        task.attempts = int(task.attempts or 0) + 1
        task.error = ""
        task.save(update_fields=["status", "attempts", "error", "updated_at"])
        task_pk = task.pk

    task = PromptTranslationTask.objects.get(pk=task_pk)
    try:
        model = _model_for(task.object_type)
        obj = model.objects.filter(pk=task.object_id).first()
        if obj is None:
            raise RuntimeError("Object no longer exists")
        bases = OBJECT_SPECS[task.object_type]
        source_lang = task.source_lang
        current_hash = compute_source_hash(obj, task.object_type, source_lang)
        if current_hash != task.source_hash:
            task.status = PromptTranslationTask.STATUS_CANCELLED
            task.error = "Superseded by a newer save"
            task.save(update_fields=["status", "error", "updated_at"])
            return True

        updates = {}
        for target_lang in task.targets or []:
            if target_lang not in LANG_LABELS or target_lang == source_lang:
                continue
            for base in bases:
                source_value = getattr(obj, f"{base}_{source_lang}", "") or ""
                if not source_value.strip():
                    continue
                translated = translate_text(
                    source_value, source_lang, target_lang,
                    is_name=base.endswith("_name"),
                )
                updates[f"{base}_{target_lang}"] = translated
        if updates:
            # update() намеренно: не дёргаем post_save и не ставим новую
            # задачу перевода; эпоху кэшей поднимаем явно.
            if any(f.name == "updated_at" for f in model._meta.fields):
                updates["updated_at"] = timezone.now()
            model.objects.filter(pk=obj.pk).update(**updates)
            bump_epoch("prompt_meta")
        task.status = PromptTranslationTask.STATUS_DONE
        task.save(update_fields=["status", "updated_at"])
    except Exception as exc:  # noqa: BLE001 — фоновый воркер не должен падать
        logger.exception("Prompt translation task #%s failed", task.pk)
        task.status = PromptTranslationTask.STATUS_FAILED
        task.error = str(exc)[:2000]
        task.save(update_fields=["status", "error", "updated_at"])
    return True


def requeue_stale_translation_tasks() -> int:
    """Вернуть зависшие running-задачи в pending (рестарт воркера)."""
    from ai.models import PromptTranslationTask

    return PromptTranslationTask.objects.filter(
        status=PromptTranslationTask.STATUS_RUNNING,
    ).update(status=PromptTranslationTask.STATUS_PENDING, updated_at=timezone.now())
