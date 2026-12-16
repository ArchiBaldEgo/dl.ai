"""Общие хелперы для клиентов AI-моделей.

Содержит:
- ``make_table_handlers(table, handler_factory, ...)`` — DRY-фабрика, которая
  по декларативной таблице моделей генерирует async-обработчики, выставляя им
  ``__name__``/``__qualname__``/``__doc__`` (замена 4 локальных копий
  ``_make_handler``/``_make_groq_handler`` в sambanova/openrouter/ollama/groq);
- ``bearer_headers(token, extra=None)`` — стандартный dict заголовков
  ``Authorization: Bearer ...`` + ``Content-Type: application/json``;
- ``proxy_bypass_session()`` — ``requests.Session`` с ``trust_env=False``
  (для внутренних HTTP-вызовов в обход HTTP_PROXY/HTTPS_PROXY);
- ``BotPoolClient`` — общий HTTP-клиент Puppeteer-бот-пула (WebPools/,
  сайты deepseek/kimi): POST /api/send с ретраями и POST /api/restart;
  веб-модули задают только конфигурацию (DRY вместо двух копий логики).
"""

import asyncio
import base64
import logging
from typing import Callable, Coroutine, Dict, Optional, Tuple

import requests

from .config import proxies
from .exceptions import extract_choice_content, map_http_error, safe_parse_response

Handler = Callable[..., Coroutine]

logger = logging.getLogger(__name__)


def bearer_headers(token: str, extra: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Вернуть стандартные заголовки для bearer-token API-запроса.

    Базовый набор: ``Authorization: Bearer <token>`` + ``Content-Type: application/json``.
    ``extra`` (опционально) дополняет/переопределяет ключи.
    """
    headers: Dict[str, str] = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    }
    if extra:
        headers.update(extra)
    return headers


async def ask_openai_compatible(
    messages: str,
    user_id: int,
    model_id: str,
    *,
    base_url: str,
    headers: Dict[str, str],
    provider: str,
    max_tokens: int = 8000,
    temperature: float = 0.7,
    label: str = "API",
    allow_reasoning_fallback: bool = False,
    images: list[dict] | None = None,
) -> Tuple[str, Optional[int], bool, bool, int]:
    """Универсальный вызов OpenAI-совместимого ``/chat/completions``.

    Один код для OpenRouter, FreePay и других OpenAI-совместимых агрегаторов:
    история диалога, разбор ответа/usage, обрезка по ``finish_reason`` и
    человеческие ошибки. Возвращает ``(текст, токенов_ответа, is_error,
    длина_обрезана, токенов_промпта)`` — тот же контракт, что у остальных
    провайдеров реестра.
    """
    from .history import conversation_history

    # В историю (Redis) пишем ТОЛЬКО текст: base64 изображения там не место.
    history = conversation_history.get(user_id)
    conversation_history.append(user_id, {"role": "user", "content": messages})
    current_message = {"role": "user", "content": messages}
    if images:
        # OpenAI-совместимые content parts: текст + image_url (data URL).
        parts = [{"type": "text", "text": messages}]
        for image in images:
            if not isinstance(image, dict) or not image.get("data"):
                continue
            encoded = base64.b64encode(image["data"]).decode("ascii")
            mime = image.get("mime") or "image/png"
            parts.append({
                "type": "image_url",
                "image_url": {"url": f"data:{mime};base64,{encoded}"},
            })
        if len(parts) > 1:
            current_message = {"role": "user", "content": parts}

    # Тот же лимит, что у ConversationHistory: текущее сообщение входит
    # в окно, а не выталкивает его за max_messages.
    history.append(current_message)
    history = history[-conversation_history.max_messages:]
    payload = {
        "model": model_id,
        "messages": history,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }

    try:
        response = await asyncio.to_thread(
            requests.post,
            f"{base_url.rstrip('/')}/chat/completions",
            json=payload,
            headers=headers,
            proxies=proxies,
            timeout=60,
        )

        if response.status_code != 200:
            # Логируем только неспецифические статусы (401/413/429 в оригинале
            # возвращались без warning — сохраняем это поведение).
            if response.status_code not in (401, 413, 429):
                logger.warning(
                    "%s API error: status=%s body=%s",
                    label,
                    response.status_code,
                    response.text[:500],
                )
            return map_http_error(response.status_code, provider), 0, True, False, 0

        obj = response.json()
        if "choices" not in obj or not obj["choices"]:
            return f"Неожиданный формат ответа от {label}.", 0, True, False, 0

        choice = obj["choices"][0]
        usage = obj.get("usage", {}) or {}
        completion_tokens = usage.get("completion_tokens", 0)
        prompt_tokens = usage.get("prompt_tokens", 0) or 0
        # content → reasoning_content → reasoning: часть моделей (в т.ч.
        # reasoning-модели FreePay) кладёт ответ только в reasoning-поле.
        # Для OpenRouter поведение прежнее (только content) — флаг ниже.
        if allow_reasoning_fallback:
            assistant_content = extract_choice_content(obj)
        else:
            assistant_content = choice["message"].get("content", "") or ""
        if not assistant_content.strip():
            logger.warning("%s model %s returned empty content", label, model_id)
            return (
                f"Модель {label} ({model_id}) вернула пустой ответ. Попробуйте позже.",
                0,
                True,
                False,
                0,
            )
        conversation_history.append(
            user_id, {"role": "assistant", "content": assistant_content}
        )
        return (
            assistant_content,
            completion_tokens,
            False,
            choice.get("finish_reason") == "length",
            int(prompt_tokens),
        )

    except requests.exceptions.ConnectionError:
        return f"Ошибка подключения к {label}.", 0, True, False, 0
    except requests.exceptions.Timeout:
        return f"Таймаут при подключении к {label}. Попробуйте позже.", 0, True, False, 0
    except Exception:
        logger.exception("Unexpected error in %s call", label)
        conversation_history.reset(user_id)
        return "Что-то пошло не так. Контекст очищен, введите новый запрос.", 0, True, False, 0


def proxy_bypass_session() -> requests.Session:
    """Вернуть ``requests.Session`` с ``trust_env=False``.

    Используется для service-вызовов (бот-пул Web DeepSeek и т.п.), которые
    не должны идти через env-прокси (HTTP_PROXY/HTTPS_PROXY).
    """
    session = requests.Session()
    session.trust_env = False
    return session


def make_table_handlers(
    table: Dict[str, object],
    handler_factory: Callable[[str, object], Handler],
    *,
    name_template: str = "ask_{key}_async",
    doc_fn: Optional[Callable[[str, object], str]] = None,
) -> Dict[str, Handler]:
    """Сгенерировать async-обработчики для каждой записи таблицы моделей.

    Для каждой пары ``(model_key, cfg)`` из ``table`` вызывает
    ``handler_factory(model_key, cfg)`` — она возвращает async-функцию
    ``(messages, user_id) -> ...``, делегирующую в generic-обработчик провайдера.
    Затем выставляет ``__name__``/``__qualname__``/``__doc__`` и регистрирует
    обработчик в возвращаемом dict под именем ``name_template.format(key=...)``.

    Args:
        table: dict ``{model_key: cfg}`` (форма cfg зависит от провайдера).
        handler_factory: ``(model_key, cfg) -> async callable``; возвращённая
            функция делегирует в ``ask_fn`` провайдера с нужными аргументами.
        name_template: шаблон имени функции (``{key}`` → ключ таблицы);
            по умолчанию ``"ask_{key}_async"`` (совпадает со старыми именами).
        doc_fn: опциональная ``(model_key, cfg) -> str`` для ``__doc__``;
            если None — ``cfg.get("description")`` (для dict-cfg) или
            ``f"{model_key} → {cfg.get('model', model_key)}"``.

    Returns:
        dict ``{handler_name: handler}`` для экспорта в модуль.
    """
    handlers: Dict[str, Handler] = {}
    for model_key, cfg in table.items():
        handler = handler_factory(model_key, cfg)
        name = name_template.format(key=model_key)
        handler.__name__ = name
        handler.__qualname__ = name
        if doc_fn is not None:
            handler.__doc__ = doc_fn(model_key, cfg)
        elif isinstance(cfg, dict):
            handler.__doc__ = cfg.get("description") or f"{model_key} → {cfg.get('model', model_key)}"
        else:
            handler.__doc__ = f"{model_key}"
        handlers[name] = handler
    return handlers


# Маркеры «мусора» — служебных данных сайта (гидрация Next.js/Remix),
# которые веб-пул иногда отдаёт вместо ответа модели (юзер видел «код
# регионов» — JSON-куски разметки страницы). Проверка на границе — простой
# эвристический чек по подстрокам; основная логика отсечения живёт в
# WebPools/worker/modules/answerSanitizer.js (единый источник правды).
SITE_GARBAGE_MARKERS = (
    "window.HYDRATION_INIT_STATE",
    "window.__INITIAL_STATE__",
    "window.__APOLLO_STATE__",
    "window.__NUXT__",
    "window.__remixContext",
    "__NEXT_DATA__",
    "self.__next_f.push",
    '"dehydratedAt"',
)

# Маркеры состояния страницы, которые считаются мусором ТОЛЬКО в JSON-контексте
# (весь ответ похож на JSON-объект) — иначе ловили бы нормальные ответы
# модели с примером JSON (ключ "queries" и т.п.).
SITE_GARBAGE_JSON_MARKERS = (
    '"mutations"',
    '"queries"',
    '"pageProps"',
)


def looks_like_site_garbage(content: str) -> bool:
    """Похож ли ответ веб-пула на служебные данные страницы (гидрацию).

    Страховка на границе: основной санитайзер — в пуле (JS), здесь ловим
    только явные маркеры, чтобы мусор не дошёл до пользователя как «ответ».
    """
    if content is None:
        return False
    text = str(content)
    if any(marker in text for marker in SITE_GARBAGE_MARKERS):
        return True
    stripped = text.strip()
    if len(stripped) >= 40 and stripped.startswith(("{", "[")):
        return any(marker in text for marker in SITE_GARBAGE_JSON_MARKERS)
    return False


class BotPoolClient:
    """HTTP-клиент Puppeteer-бот-пула (WebPools/, сайты deepseek/kimi).

    Общий протокол у пулов одинаковый: ``POST /api/send`` (с ретраями,
    Retry-After backoff и распознаванием устаревших селекторов) и
    ``POST /api/restart`` (автоподъём воркеров для health-check).
    Модули-провайдеры (``web_deepseek.py``, ``web_kimi.py``) задают только
    конфигурацию — вся логика живёт здесь.

    Args:
        base_url: URL пула (BOT_POOL_URL / KIMI_POOL_URL, loopback).
        model: строка модели в payload пула ("deepseek" / "kimi").
        label: человекочитаемое имя для сообщений об ошибках ("Web DeepSeek").
        provider: ключ для ``map_http_error`` ("web_deepseek" / "web_kimi").
        site_label: имя сайта для сообщения об изменённой вёрстке
            ("DeepSeek" / "Kimi").
        selector_doc: путь к файлу селекторов в этом сообщении
            ("WebPools/sites/deepseek.js" / "WebPools/sites/kimi.js").
    """

    def __init__(
        self,
        *,
        base_url: str,
        model: str,
        label: str,
        provider: str,
        site_label: str,
        selector_doc: str,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.label = label
        self.provider = provider
        self.site_label = site_label
        self.selector_doc = selector_doc

    def _retry_after_seconds(self, response) -> int:
        """Retry-After header от bot-пула (429/503 — боты заняты/стартуют), 0 если нет."""
        try:
            val = int((response.headers.get("Retry-After") or "").strip())
            if val > 0:
                return val
        except (TypeError, ValueError):
            pass
        return 0

    def _post_to_bot_pool(self, payload: dict, timeout_seconds: int = 120) -> requests.Response:
        """Internal service call must bypass env proxies (HTTP_PROXY/HTTPS_PROXY)."""
        session = proxy_bypass_session()
        try:
            return session.post(
                f"{self.base_url}/api/send",
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=timeout_seconds,
            )
        finally:
            session.close()

    POOL_EMPTY_MESSAGE = (
        "Бот-пул {site} пуст: нет ни одного готового бота "
        "(Chromium не установлен или бот не залогинен)."
    )

    GARBAGE_ANSWER_MESSAGE = (
        "Модель вернула вместо ответа служебные данные сайта "
        "(гидрация страницы) — попробуйте ещё раз."
    )

    EMPTY_ANSWER_MESSAGE = "Модель вернула пустой ответ — попробуйте ещё раз."

    def pool_state(self) -> str:
        """Состояние пула по GET /health: «live» | «empty» | «» (не отвечает).

        «live» — есть хотя бы один готовый/занятый/запускающийся бот (запросу
        это ещё может кончиться успехом); «empty» — мёртвый пул: Chromium не
        установлен (локальная сборка без прокси) или бот не залогинен/упал —
        дальше ретраить бессмысленно.
        """
        session = proxy_bypass_session()
        try:
            response = session.get(f"{self.base_url}/health", timeout=10)
            obj = response.json()
            if not obj.get("ok"):
                return ""
            live = any(int(obj.get(f"{name}_count") or 0) > 0
                       for name in ("ready", "busy", "starting"))
            return "live" if live else "empty"
        except Exception:
            return ""
        finally:
            session.close()

    def empty_pool_message(self) -> str:
        return self.POOL_EMPTY_MESSAGE.format(site=self.site_label)

    def restart(self, timeout_seconds: int = 30) -> bool:
        """Ask the bot pool to restart its workers (автоподъём).

        Returns True if the pool acknowledged the restart, False on network/HTTP
        failure. Never raises — callers (the health check) treat a failed restart
        as "still down" and log it.
        """
        session = proxy_bypass_session()
        try:
            response = session.post(
                f"{self.base_url}/api/restart",
                json={},
                headers={"Content-Type": "application/json"},
                timeout=timeout_seconds,
            )
            if response.status_code < 300:
                logger.info("%s bot pool restart acknowledged: %s", self.label, response.text[:200])
                return True
            logger.warning("%s bot pool restart returned HTTP %s", self.label, response.status_code)
            return False
        except Exception as exc:
            logger.warning("%s bot pool restart failed: %s", self.label, exc)
            return False
        finally:
            session.close()

    async def ask(self, msg: str, user_id: int, thinking: bool) -> Tuple[str, int, bool, bool, int]:
        """Отправить сообщение в бот-пул и вернуть (text, tokens, is_error).

        До 3 попыток: таймаут/обрыв соединения и 429/5xx — с backoff
        (уважаем Retry-After); устаревшие селекторы сайта — сразу понятная
        ошибка без ретраев.
        """
        payload = {
            "model": self.model,
            "user_id": user_id,
            "thinking": thinking,
            "message": msg,
        }
        max_attempts = 3
        for attempt in range(1, max_attempts + 1):
            try:
                response = await asyncio.to_thread(self._post_to_bot_pool, payload, 300)
            except requests.Timeout:
                if attempt < max_attempts:
                    wait = min(attempt * 5, 20)
                    logger.warning("%s bot pool timeout (300s), retrying in %ss (attempt %s/%s)", self.label, wait, attempt, max_attempts)
                    await asyncio.sleep(wait)
                    continue
                return f"Таймаут при подключении к {self.label} (300с). Попробуйте позже.", 0, True, False, 0
            except requests.ConnectionError as exc:
                if attempt < max_attempts:
                    wait = min(attempt * 3, 15)
                    logger.warning("%s bot pool connection error: %s, retrying in %ss (attempt %s/%s)", self.label, exc, wait, attempt, max_attempts)
                    await asyncio.sleep(wait)
                    continue
                return f"Ошибка подключения к {self.label}: {exc}", 0, True, False, 0

            logger.debug("%s bot pool response status: %s (attempt %s/%s)", self.label, response.status_code, attempt, max_attempts)

            if response.status_code == 200:
                obj, error_message = safe_parse_response(response.text)
                if obj is None:
                    return error_message, 0, True, False, 0
                content = (obj.get("data") or {}).get("content") or ""
                # СТРАХОВКА НА ГРАНИЦЕ: пул иногда отдаёт вместо ответа
                # служебные данные сайта (гидрация страницы: window.
                # HYDRATION_INIT_STATE={...}, __NEXT_DATA__ и т.п.). Такой
                # текст — не ответ модели: показываем честную ошибку, а не
                # мусор (в пуле мусор режется на уровне worker/server.js).
                if looks_like_site_garbage(content):
                    logger.warning("%s bot pool returned site garbage instead of an answer", self.label)
                    return self.GARBAGE_ANSWER_MESSAGE, 0, True, False, 0
                if not content.strip():
                    return self.EMPTY_ANSWER_MESSAGE, 0, True, False, 0
                # Пул не отдаёт usage — токены 0 (честно: «учёт недоступен»).
                return content, 0, False, False, 0

            if response.status_code in (429, 500, 502, 503, 504):
                # 429 — все боты pool заняты (pool шлёт Retry-After, ~3с): транзитная
                # загрузка, короткое ожидание часто даёт боту освободиться — ретраимся.
                # 5xx — серверная ошибка pool/бота. Особый случай: сайт изменил
                # вёрстку → селекторы устарели, retry бесполезен. Сразу вернём
                # понятную ошибку (экономит ~15 мин 3×300с retry-ей).
                reason = ""
                if response.status_code != 429:
                    try:
                        obj, _ = safe_parse_response(response.text)
                        if obj:
                            reason = obj.get("reason") or ""
                    except Exception:
                        pass
                    if "UI may have changed" in reason or "All answer XPath selectors failed" in reason:
                        return (f"{self.site_label} изменил интерфейс сайта — селекторы bot-пула устарели, "
                                f"нужно обновить {self.selector_doc}."), 0, True, False, 0
                    # Пул сам отсёк мусор (гидрация страницы) — ретраить бессмысленно:
                    # отдаём честную ошибку сразу.
                    if "GARBAGE_ANSWER" in reason:
                        logger.warning("%s bot pool rejected the answer as site garbage: %s", self.label, reason[:200])
                        return self.GARBAGE_ANSWER_MESSAGE, 0, True, False, 0
                if attempt < max_attempts:
                    # Уважаем Retry-After (429/503 — бот освобождается/стартует),
                    # иначе мягкий backoff; ограничиваем сверху, чтобы не висеть.
                    wait = self._retry_after_seconds(response) or min(attempt * 3, 15)
                    wait = min(wait, 20)
                    logger.warning("%s bot pool returned %s, retrying in %ss (attempt %s/%s)", self.label, response.status_code, wait, attempt, max_attempts)
                    await asyncio.sleep(wait)
                    continue

            # Мёртвый пул (ни одного готового/занятого/запускающегося бота) — это
            # не «ограничение частоты» и не «инициализация»: Chromium не установлен
            # (локальная сборка без прокси) или бот не залогинен. Текст map_http_error
            # (429 «заняты» / 503 «инициализируется») об этом лжёт — отвечаем прямо.
            # Живой пул с запускающимся ботом (503 bot_starting) сохраняет прежние
            # формулировки — старт может доехать.
            if response.status_code in (429, 500, 502, 503, 504) and self.pool_state() == "empty":
                return self.empty_pool_message(), 0, True, False, 0

            return map_http_error(response.status_code, self.provider), 0, True, False, 0
