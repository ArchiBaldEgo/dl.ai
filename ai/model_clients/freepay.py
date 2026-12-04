"""FreePay API клиент — OpenAI-совместимый агрегатор.

Base URL: https://api.freepay.space/v1 (OpenAI SDK-совместимый
``/chat/completions``). Ключ и адрес читаются из ``.env``
(``FREEPAY_API_KEY`` / ``FREEPAY_BASE_URL``); провайдер включается флагом
``AI_ENABLE_FREEPAY`` (по умолчанию выключен, как Groq/SambaNova).

Декларативная таблица моделей: новая модель — одна строка здесь + одна
запись в ``registry.py`` (обработчики генерирует ``make_table_handlers``).
"""

from ._base import ask_openai_compatible, bearer_headers, make_table_handlers
from .config import FREEPAY_API_KEY, FREEPAY_BASE_URL

# --- Декларативная таблица моделей ---
# Ключ → (model_id, max_tokens, description)
FREEPAY_MODELS: dict[str, dict] = {
    "FreePay_Auto": {
        "model": "auto",
        "max_tokens": 8000,
        "description": "FreePay Auto — автовыбор модели под запрос",
    },
    "FreePay_Free": {
        "model": "freepay-free",
        "max_tokens": 8000,
        "description": "FreePay Free — бесплатная модель",
    },
    "FreePay_Claude_Fable_5_2": {
        "model": "claude-fable-5-2",
        "max_tokens": 8000,
        "description": "FreePay Claude Fable 5.2",
    },
    "FreePay_GPT_5_4_Mini": {
        "model": "gpt-5.4-mini",
        "max_tokens": 8000,
        "description": "FreePay GPT-5.4 Mini",
    },
}


def _get_headers() -> dict:
    """Заголовки запроса; без ключа — только Content-Type (локальный тест)."""
    if not FREEPAY_API_KEY:
        return {"Content-Type": "application/json"}
    return bearer_headers(FREEPAY_API_KEY)


def _freepay_handler_factory(model_key: str, cfg: dict):
    model_id = cfg["model"]
    max_tokens = cfg["max_tokens"]

    async def handler(messages: str, user_id: int):
        return await ask_openai_compatible(
            messages,
            user_id,
            model_id,
            base_url=FREEPAY_BASE_URL,
            headers=_get_headers(),
            provider="freepay",
            max_tokens=max_tokens,
            label="FreePay",
            allow_reasoning_fallback=True,
        )

    return handler


globals().update(
    make_table_handlers(
        FREEPAY_MODELS,
        _freepay_handler_factory,
        doc_fn=lambda key, cfg: cfg["description"],
    )
)
