"""Лёгкие сериализаторы для API-ответов AI-приложения.

Преобразуют ORM-объекты в словари для JsonResponse. Поддерживают локализацию
имён через get_localized_name. Не используют DRF — простые функции.
"""

from ai.core.i18n import get_localized_name
from .models import Prompt


def programming_language(language):
    """Сериализует ProgrammingLanguage в словарь (id, language_name, name)."""
    return {
        "id": language.id,
        "language_name": language.language_name,
        "name": language.language_name,
    }


def topic(obj, ui_language=""):
    """Сериализует Topic в словарь с локализованным названием."""
    return {
        "id": obj.id,
        "topic_name": obj.topic_name_ru,
        "name": get_localized_name(obj, ui_language, "topic_name"),
        "programming_language": obj.programming_language_id,
    }


def prompt(obj, ui_language=""):
    """Сериализует Prompt в словарь, включая effective_text с подстановкой плейсхолдеров."""
    return {
        "id": obj.id,
        "topic_id": obj.topic_id,
        "topic__programming_language": obj.topic.programming_language_id if obj.topic else None,
        # Собственный язык промпта (FK, миграция 0048): без темы — промпт
        # действует на весь язык; фронт-фильтр промптов учитывает его.
        "programming_language_id": obj.programming_language_id,
        "prompt_name": obj.prompt_name_ru,
        "name": get_localized_name(obj, ui_language, "prompt_name"),
        "prompt_text": obj.prompt_text_ru,
        "effective_text": obj.get_effective_text(ui_language, ""),
        "shared_prompt_id": obj.shared_prompt_id,
        "shared_prompt__prompt_name": obj.shared_prompt.prompt_name_ru if obj.shared_prompt else None,
        "is_shared": bool(obj.shared_prompt),
        # Режим страницы, на которой промпт предлагается (solve/find_error).
        # Фолбэк "solve" — страховка для строк, записанных до миграции 0044.
        "mode": obj.mode or Prompt.MODE_SOLVE,
    }


def shared_prompt(obj, ui_language=""):
    """Сериализует SharedPrompt в словарь, включая список language_ids и mode."""
    return {
        "id": obj.id,
        "prompt_name": obj.prompt_name_ru,
        "name": get_localized_name(obj, ui_language, "prompt_name"),
        "prompt_text": obj.prompt_text_ru,
        "effective_text": obj.get_effective_text(ui_language, ""),
        # Из prefetch-кэша: values_list() игнорировал prefetch_related и делал
        # отдельный запрос на каждый общий промпт списка.
        "language_ids": [lang.id for lang in obj.programming_languages.all()],
        "mode": obj.mode or "",
    }


def shared_prompt_with_dates(obj, ui_language=""):
    """Сериализует SharedPrompt с дополнительными полями created_at и updated_at."""
    data = shared_prompt(obj, ui_language)
    data["created_at"] = obj.created_at.isoformat() if obj.created_at else None
    data["updated_at"] = obj.updated_at.isoformat() if obj.updated_at else None
    return data


def arm_prompt_binding(obj):
    """Сериализует ArmPromptBinding для авто-подстановки промпта на ARM-страницах.

    Компактный формат: фронт ищет запись по (language_id, topic_id, mode) и
    подставляет prompt_id в селект промпта. ``prompt_name`` — для подписи
    «Промпт по умолчанию: …» без загрузки списка промптов (ручной выбор
    промпта на ARM-страницах убран).
    """
    return {
        "id": obj.id,
        "language_id": obj.programming_language_id,
        "topic_id": obj.topic_id,
        "mode": obj.mode,
        "prompt_id": obj.prompt_id,
        "prompt_name": obj.prompt.prompt_name_ru if obj.prompt else "",
    }
