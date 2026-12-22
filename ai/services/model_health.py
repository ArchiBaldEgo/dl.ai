"""Проверка доступности AI-моделей и планировщик health-check.

Ежедневно в 04:00 МСК запускает проверку всех моделей из MODEL_CATALOG_KEYS
и активных личных моделей пользователей (AIUserModel, ключ ``User_<pk>``):
отправляет healthcheck-промпт ("1+1=?"), проверяет ответ на "2",
сохраняет результат в AIModelAvailability.

При недоступности Web DeepSeek моделей — пытается перезапустить бот-пул
(автоподъём). Поддерживает ручной refresh через trigger_model_health_refresh_async.

Планировщик работает в daemon-потоке, запускается из apps.py.
"""

import os
import re
import threading
import time
import logging
import uuid
from datetime import time as dtime, timedelta
from time import perf_counter
from asgiref.sync import async_to_sync
from django.db import close_old_connections, transaction
from django.db.models import Max, Q
from django.utils import timezone

from django.conf import settings

from ai.core.constants import MOSCOW_TZ
from ai.models import AIModelAvailability, AIModelHealthRun

# Промпт для healthcheck: простой вопрос, ответ — одна цифра "2".
HEALTHCHECK_PROMPT = "Ответь только одной цифрой без пояснений: 1+1=?"

logger = logging.getLogger(__name__)
_scheduler_lock = threading.Lock()
_scheduler_started = False
_manual_refresh_lock = threading.Lock()
_manual_refresh_started = False

# Прогресс текущего/последнего sweep для меню «Процессы» (active_runs.py) и
# страницы статуса моделей. Sweep общий (ручной запуск, планировщик 04:00,
# self-heal со страниц) и без владельца — запись глобальная, видна каждому
# админу. Завершённое состояние живёт до следующего sweep'а; окно показа в
# меню фильтрует active_runs по since_ts (как у остальных типов прогонов).
_refresh_progress_lock = threading.Lock()
_refresh_progress = {}

from ai.model_clients import registry
from ai.model_clients.registry import IMPLEMENTED_CAPABILITIES
from ai.model_clients.web_deepseek import restart_bot_pool
from ai.model_clients.web_kimi import restart_kimi_bot_pool

# Web DeepSeek models served by the WebPools/ pool (site deepseek) — candidates for auto-recovery.
WEB_DEEPSEEK_KEYS = ("Web_DeepSeek", "Web_DeepSeek_Thinking")
# Web Kimi models served by the WebPools/ pool (site kimi) — candidates for auto-recovery.
WEB_KIMI_KEYS = ("Web_Kimi",)
# Модель → её BotPoolClient (клиент умеет спросить /health пула о готовых ботах).
from ai.model_clients.web_deepseek import _client as _web_deepseek_pool_client  # noqa: E501
from ai.model_clients.web_kimi import _client as _kimi_pool_client

_WEB_POOL_CLIENTS = {
    **{key: _web_deepseek_pool_client for key in WEB_DEEPSEEK_KEYS},
    **{key: _kimi_pool_client for key in WEB_KIMI_KEYS},
}
_AUTORECOVERY_BACKOFF_SECONDS = 8

# Health checks only exercise the models defined in the registry below.
# Берём список моделей из registry — единый источник истины.
from ai.model_clients.registry import registry as _model_registry
MODEL_CATALOG_KEYS = list(_model_registry.keys())

# Concrete error signatures the model clients actually return on a failed call.
# We deliberately do NOT use loose stems like "ошибка"/"недоступ"/"подключени"/
# "таймаут" here: a healthy reasoning-model reply to the one-digit healthcheck
# prompt can still contain those words ("ошибки нет", "если таймаут…"), which
# caused false negatives. These specific phrases never appear in a genuine
# "2"-only reply, so a present correct answer wins unless one of them shows up.
_DEFINITE_ERROR_MARKERS = (
    "ошибка api",
    "таймаут при подключении",
    "бот не авторизован",
    "неправильный запрос",
    "все боты заняты",
    "бот инициализируется слишком долго",
    "закончились кредиты",
    "требуется оплата",
    "код 402",
    "превышен лимит",
    "rate limit",
    "unauthorized",
    "не авторизован",
    "not found",
    "пустой ответ",
    "timeout",
)

# Transient failures worth one retry before marking a model down — a slow
# cold-start of a now-working provider should not flip is_available to False.
_TRANSIENT_MARKERS = (
    "таймаут",
    "timeout",
    "инициализируется",
    "пустой ответ",
    "подключении",
    "temporarily",
    "временно",
)

_TWO_RE = re.compile(r"(^|\D)2(\D|$)")
_WORD_ANSWER_RE = re.compile(r"^(два|two)\b", re.IGNORECASE)
_TRANSIENT_RETRY_DELAY = 5.0
_HTTP_CODE_RE = re.compile(r"\b(\d{3})\b")

_HTTP_CODE_LABELS = {
    200: "OK",
    400: "Неправильный запрос",
    401: "Не авторизован",
    402: "Требуется оплата (закончились кредиты)",
    403: "Доступ запрещён",
    404: "Не найдено",
    408: "Таймаут запроса",
    429: "Слишком много запросов",
    500: "Внутренняя ошибка сервера",
    502: "Ошибка шлюза",
    503: "Сервис недоступен",
    504: "Таймаут шлюза",
}


def get_health_window_date(now=None):
    """Возвращает дату текущего health-окна (04:00 МСК — граница между днями).

    Если текущее время в МСК раньше 04:00, окно относится к предыдущему дню.
    """
    current = now or timezone.now()
    moscow_now = current.astimezone(MOSCOW_TZ)
    window_date = moscow_now.date()
    if moscow_now.time() < dtime(4, 0):
        window_date -= timedelta(days=1)
    return window_date


def _extract_response_text(result):
    if isinstance(result, tuple):
        if len(result) > 0 and result[0] is not None:
            return str(result[0]).strip()
        return ""
    if result is None:
        return ""
    return str(result).strip()


def _is_healthy_response(response_text):
    """A reply is healthy iff it carries the correct answer, UNLESS it is a
    definite client/API error string.

    The correct answer (digit ``2`` or word form ``два``/``two``) is checked
    AFTER the definite-error markers so that a healthy reply which happens to
    contain an error word (reasoning models narrating "ошибки нет, ответ 2")
    is not marked down. Definite API errors ("Ошибка API (код 402)", "rate
    limit") are still detected first, so a rate-limit message containing "2
    минуты" stays unhealthy.
    """
    if not response_text:
        return False

    low = response_text.lower().strip()
    if any(marker in low for marker in _DEFINITE_ERROR_MARKERS):
        return False

    if _TWO_RE.search(response_text):
        return True

    if _WORD_ANSWER_RE.match(low):
        return True

    return False


def _extract_http_code_from_message(message):
    """Try to recover an HTTP status code from a model error message."""
    if not message:
        return None
    match = _HTTP_CODE_RE.search(message)
    if match:
        code = int(match.group(1))
        if 100 <= code < 600:
            return code
    return None


def get_http_code_label(code):
    """Return a short Russian description for an HTTP status code."""
    if code is None:
        return "Нет ответа / сетевая ошибка"
    if code in _HTTP_CODE_LABELS:
        return _HTTP_CODE_LABELS[code]
    if 200 <= code < 300:
        return "Успешный ответ"
    if 300 <= code < 400:
        return "Перенаправление"
    if 400 <= code < 500:
        return "Ошибка в запросе"
    if 500 <= code < 600:
        return "Ошибка сервера"
    return f"Неизвестный код ({code})"


def get_runtime_model_handlers():
    """Возвращает словарь доступных обработчиков моделей {key: {title, handler}}.

    Использует registry из model_clients. Только модели из MODEL_CATALOG_KEYS.
    """
    handlers = {}
    for key in MODEL_CATALOG_KEYS:
        handler = registry.handler(key)
        if handler:
            handlers[key] = {
                "title": registry.title(key),
                "handler": handler,
            }
    return handlers


def _make_user_model_health_handler(model):
    """Async-обработчик health-check для личной модели (через call_user_model).

    Ошибку вызова нормализуем в текст с маркером «Ошибка API:»: контракт
    ``call_user_model`` — кортеж с флагом ``is_error``, а классификатор
    ``_is_healthy_response`` смотрит только текст ответа. Без маркера
    сообщение об ошибке, случайно содержащее цифру «2», могло бы сойти за
    здоровый ответ healthcheck-промпта.
    """
    async def handler(message, client_id=""):
        from ai.services.user_models import call_user_model

        result = await call_user_model(model, message, client_id)
        content = result[0] if result else ""
        is_error = bool(result[2]) if result and len(result) > 2 else False
        if is_error:
            return (f"Ошибка API: {content}", 0, True, False, 0)
        return result

    return handler


def _user_model_health_targets():
    """Цели health-check для активных личных моделей пользователей."""
    from ai.services.user_models import (
        active_user_models_for_health,
        user_model_health_title,
        user_model_key,
    )

    targets = []
    for model in active_user_models_for_health():
        title = user_model_health_title(model)
        targets.append({
            "key": user_model_key(model),
            "title": title,
            "handler_info": {
                "title": title,
                "handler": _make_user_model_health_handler(model),
            },
        })
    return targets


def _health_check_targets(handlers):
    """Полный список целей sweep'а: статичный каталог + активные личные модели."""
    targets = [
        {
            "key": key,
            "title": registry.title(key),
            "handler_info": handlers.get(key),
        }
        for key in MODEL_CATALOG_KEYS
    ]
    targets.extend(_user_model_health_targets())
    return targets


def _save_availability(window_date, key, title, is_available, response_time_ms, last_message, last_http_code=None):
    AIModelAvailability.objects.update_or_create(
        model_key=key,
        window_date=window_date,
        defaults={
            "model_title": title,
            "is_available": is_available,
            "response_time_ms": response_time_ms,
            "last_http_code": last_http_code,
            "last_message": (last_message or "")[:2000],
        },
    )


def _looks_transient(response_text, exc=None):
    """Heuristic: did the call fail in a way worth one retry before giving up?

    Cold-start timeouts, "bot initializing too long", empty replies and
    connection exceptions all qualify. Definite API errors (401/402/rate
    limit) do NOT — retrying those just burns time and tokens.
    """
    if exc is not None:
        return True
    if not response_text:
        return True
    low = response_text.lower()
    return any(marker in low for marker in _TRANSIENT_MARKERS)


def _invoke_healthcheck(handler, window_date, key):
    """Call a model handler with the healthcheck prompt.

    Returns ``(response_text, elapsed_ms, exc)`` where exactly one of
    ``response_text``/``exc`` is populated.
    """
    started = perf_counter()
    try:
        result = async_to_sync(handler)(
            HEALTHCHECK_PROMPT,
            f"health-{window_date.isoformat()}-{key}",
        )
        elapsed_ms = int((perf_counter() - started) * 1000)
        return _extract_response_text(result), elapsed_ms, None
    except Exception as exc:
        elapsed_ms = int((perf_counter() - started) * 1000)
        return "", elapsed_ms, exc


def _check_one_model(key, title, handler_info, window_date):
    """Run the healthcheck prompt against one model and persist availability.

    Returns a detail dict ``{key, title, is_available, last_http_code,
    last_message, response_time_ms}`` so callers (the management command, the
    auto-recovery path) can surface per-model HTTP code + response text without
    re-reading the DB.

    A first attempt that fails in a transient way (cold-start timeout, empty
    reply, connection error) gets ONE retry after a short backoff, so a
    now-working provider is not marked down because its first call was slow.
    Definite API errors (401/402/rate limit) are not retried.
    """
    if not handler_info:
        _save_availability(
            window_date=window_date,
            key=key,
            title=title,
            is_available=False,
            response_time_ms=None,
            last_message="Handler not found",
            last_http_code=None,
        )
        return {
            "key": key,
            "title": title,
            "is_available": False,
            "last_http_code": None,
            "last_message": "Handler not found",
            "response_time_ms": None,
        }

    handler = handler_info["handler"]

    # Web_* модели: мёртвый бот-пул (0 готовых/занятых/запускающихся ботов)
    # диагностируется напрямую через /health пула — ask-пинг против пустого пула
    # лишь потянет 3 ретрая 429/503 с backoff'ом. Пул не отвечает или запускается
    # (пул не отвечает или запускается, pool_state ≠ «empty») — проверяем
    # ask-пингом как прежде.
    pool_client = _WEB_POOL_CLIENTS.get(key)
    if pool_client is not None and pool_client.pool_state() == "empty":
        message = pool_client.empty_pool_message()
        _save_availability(
            window_date=window_date,
            key=key,
            title=title,
            is_available=False,
            response_time_ms=None,
            last_message=message,
            last_http_code=429,
        )
        return {
            "key": key,
            "title": title,
            "is_available": False,
            "last_http_code": 429,
            "last_message": message,
            "response_time_ms": None,
        }

    response_text, elapsed_ms, exc = _invoke_healthcheck(handler, window_date, key)
    is_available = exc is None and _is_healthy_response(response_text)

    if not is_available and _looks_transient(response_text, exc):
        time.sleep(_TRANSIENT_RETRY_DELAY)
        response_text, elapsed_ms, exc = _invoke_healthcheck(handler, window_date, key)
        is_available = exc is None and _is_healthy_response(response_text)

    if exc is not None:
        message = f"Health check exception: {exc}"
        _save_availability(
            window_date=window_date,
            key=key,
            title=title,
            is_available=False,
            response_time_ms=elapsed_ms,
            last_message=message,
            last_http_code=None,
        )
        return {
            "key": key,
            "title": title,
            "is_available": False,
            "last_http_code": None,
            "last_message": message,
            "response_time_ms": elapsed_ms,
        }

    # Model handlers only return text/tokens, not the raw status code.
    # We try to recover the HTTP code from error messages when possible.
    # For healthy responses we assume the HTTP status was 200.
    last_http_code = 200 if is_available else _extract_http_code_from_message(response_text)

    _save_availability(
        window_date=window_date,
        key=key,
        title=title,
        is_available=is_available,
        response_time_ms=elapsed_ms,
        last_message=response_text,
        last_http_code=last_http_code,
    )
    return {
        "key": key,
        "title": title,
        "is_available": is_available,
        "last_http_code": last_http_code,
        "last_message": response_text,
        "response_time_ms": elapsed_ms,
    }


def _maybe_autorecover_web_deepseek(handlers, window_date):
    """Restart the bot pool and re-check Web DeepSeek if it is down.

    Gated by ``AI_WEB_DEEPSEEK_AUTORECOVERY`` (default True). Only acts when at
    least one Web DeepSeek model is unavailable; restarts the pool once, waits
    briefly, re-checks the down models, and annotates ``last_message`` with the
    auto-recovery outcome. Never raises.
    """
    if not getattr(settings, "AI_WEB_DEEPSEEK_AUTORECOVERY", True):
        return

    # ОДИН запрос на все ключи вместо запроса на каждый (было N+1 на цикле).
    available = {
        row["model_key"]: row["is_available"]
        for row in AIModelAvailability.objects.filter(
            window_date=window_date, model_key__in=WEB_DEEPSEEK_KEYS
        ).values("model_key", "is_available")
    }
    down_keys = [
        key for key in WEB_DEEPSEEK_KEYS
        if not available.get(key, False)
    ]

    if not down_keys:
        return

    logger.info("Web DeepSeek down (%s); attempting bot-pool auto-recovery", down_keys)
    restarted = restart_bot_pool()
    if not restarted:
        # Annotate the down models, but never let a transient DB error here
        # escape — the docstring says "Never raises", and the per-model rows
        # were already persisted during the sweep; a DB hiccup now must not
        # flip the whole health run to FAILED. Mirrors the re-check branch.
        try:
            for key in down_keys:
                _save_availability(
                    window_date=window_date,
                    key=key,
                    title=registry.title(key),
                    is_available=False,
                    response_time_ms=None,
                    last_message="Автоподъём не удался: бот-пул недоступен",
                    last_http_code=None,
                )
        except Exception:
            logger.warning("Failed to annotate bot-pool restart failure", exc_info=True)
        return

    # Give the freshly spawned bot a moment to come up before re-checking.
    time.sleep(_AUTORECOVERY_BACKOFF_SECONDS)

    for key in down_keys:
        title = registry.title(key)
        handler_info = handlers.get(key)
        detail = _check_one_model(key, title, handler_info, window_date)
        is_up = detail["is_available"]
        # Annotate the result so operators can see auto-recovery happened.
        # The availability row was already persisted by _check_one_model; this
        # is a cosmetic annotation only, so a transient DB error here must never
        # escape and flip the whole health run to FAILED (per docstring).
        try:
            row = AIModelAvailability.objects.filter(
                window_date=window_date, model_key=key
            ).first()
            if row:
                suffix = " [автоподъём: ок]" if is_up else " [автоподъём: модель всё ещё недоступна]"
                row.last_message = (row.last_message or "")[:1900] + suffix
                row.save(update_fields=["last_message"])
        except Exception:
            logger.warning("Failed to annotate auto-recovery outcome for %s", key, exc_info=True)


def _maybe_autorecover_kimi(handlers, window_date):
    """Restart the Kimi bot pool and re-check Web Kimi if it is down.

    Зеркало ``_maybe_autorecover_web_deepseek`` для Kimi-пула. Gate
    ``AI_WEB_KIMI_AUTORECOVERY`` (default True). Only acts when the Web Kimi
    model is unavailable; restarts the pool once, waits briefly, re-checks the
    down model, and annotates ``last_message`` with the auto-recovery outcome.
    Never raises.
    """
    if not getattr(settings, "AI_WEB_KIMI_AUTORECOVERY", True):
        return

    # ОДИН запрос на все ключи вместо запроса на каждый (было N+1 на цикле).
    available = {
        row["model_key"]: row["is_available"]
        for row in AIModelAvailability.objects.filter(
            window_date=window_date, model_key__in=WEB_KIMI_KEYS
        ).values("model_key", "is_available")
    }
    down_keys = [
        key for key in WEB_KIMI_KEYS
        if not available.get(key, False)
    ]

    if not down_keys:
        return

    logger.info("Web Kimi down (%s); attempting bot-pool auto-recovery", down_keys)
    restarted = restart_kimi_bot_pool()
    if not restarted:
        try:
            for key in down_keys:
                _save_availability(
                    window_date=window_date,
                    key=key,
                    title=registry.title(key),
                    is_available=False,
                    response_time_ms=None,
                    last_message="Автоподъём не удался: бот-пул Kimi недоступен",
                    last_http_code=None,
                )
        except Exception:
            logger.warning("Failed to annotate Kimi bot-pool restart failure", exc_info=True)
        return

    time.sleep(_AUTORECOVERY_BACKOFF_SECONDS)

    for key in down_keys:
        title = registry.title(key)
        handler_info = handlers.get(key)
        detail = _check_one_model(key, title, handler_info, window_date)
        is_up = detail["is_available"]
        try:
            row = AIModelAvailability.objects.filter(
                window_date=window_date, model_key=key
            ).first()
            if row:
                suffix = " [автоподъём: ок]" if is_up else " [автоподъём: модель всё ещё недоступна]"
                row.last_message = (row.last_message or "")[:1900] + suffix
                row.save(update_fields=["last_message"])
        except Exception:
            logger.warning("Failed to annotate Kimi auto-recovery outcome for %s", key, exc_info=True)


def _refresh_progress_start(total):
    """Инициализирует состояние прогресса sweep'а (вызывается только победителем guard'а)."""
    now_ts = time.time()
    with _refresh_progress_lock:
        _refresh_progress.update({
            "run_id": uuid.uuid4().hex,
            "status": "running",
            "total": total,
            "completed": 0,
            "current": "",
            "created_at_ts": now_ts,
            "updated_at_ts": now_ts,
        })


def _refresh_progress_tick(completed, current):
    with _refresh_progress_lock:
        _refresh_progress["completed"] = completed
        _refresh_progress["current"] = current
        _refresh_progress["updated_at_ts"] = time.time()


def _refresh_progress_finish(status):
    with _refresh_progress_lock:
        _refresh_progress["status"] = status
        _refresh_progress["current"] = ""
        _refresh_progress["updated_at_ts"] = time.time()


def get_refresh_progress():
    """Копия состояния прогресса текущего/последнего sweep'а (для страницы статуса)."""
    with _refresh_progress_lock:
        return dict(_refresh_progress)


def list_model_refresh_runs(since_ts=0.0):
    """Запись sweep'а для меню «Процессы» — в форме list_user_runs раннеров.

    Sweep безличный (без user_id) — запись глобальная; running виден всегда,
    завершённый — только обновлённый не раньше ``since_ts`` (окно уведомлений).
    """
    with _refresh_progress_lock:
        progress = dict(_refresh_progress)
    if not progress:
        return []
    status = progress.get("status", "")
    if status != "running" and float(progress.get("updated_at_ts") or 0.0) < since_ts:
        return []
    return [{
        "run_id": progress.get("run_id", ""),
        "run_type": "model_refresh",
        "name": "",
        "page_url": "/ai/admin/arm/models/",
        "status": status,
        "completed": int(progress.get("completed") or 0),
        "total": int(progress.get("total") or 0),
        "current": progress.get("current", ""),
        "created_at_ts": float(progress.get("created_at_ts") or 0.0),
        "updated_at_ts": float(progress.get("updated_at_ts") or 0.0),
    }]


def run_model_health_check(force=False, on_model_checked=None):
    """Запускает проверку доступности всех моделей для текущего health-окна.

    force=True — повторная проверка даже если окно уже COMPLETED.
    on_model_checked — callback, вызывается после каждой модели с detail-словарём.
    Возвращает True, если проверка была выполнена; False, если пропущена (уже идёт).
    """
    window_date = get_health_window_date()
    now = timezone.now()

    with transaction.atomic():
        run = (
            AIModelHealthRun.objects.select_for_update()
            .filter(window_date=window_date)
            .first()
        )

        if run is None:
            # Cold start: no row for this window yet. get_or_create on the
            # unique window_date guarantees exactly ONE process wins the create
            # race (a loser's INSERT raises IntegrityError and get_or_create
            # re-gets the winner's row). Only the creator may proceed to the
            # sweep; everyone else observes the winner's RUNNING status below
            # and bails. Without this, N Daphne workers booting at once would
            # all sweep + auto-recover the bot pool concurrently.
            run, created = AIModelHealthRun.objects.get_or_create(
                window_date=window_date,
                defaults={
                    "status": AIModelHealthRun.STATUS_RUNNING,
                    "started_at": now,
                    "finished_at": None,
                    "error_message": "",
                },
            )
        else:
            created = False

        if not created:
            if run.status == AIModelHealthRun.STATUS_COMPLETED and not force:
                return False
            # An actively-running run (started <45min ago) must never be
            # double-run, NOT EVEN with force=True. force is for re-running a
            # COMPLETED or a stale (>45min) run; letting it bypass this guard
            # would let two concurrent --force / admin-refresh invocations
            # (which only do a racy read-only pre-check before calling us) both
            # sweep the 12 models and both call restart_bot_pool concurrently.
            # The row lock we hold here is the real serialization point, so this
            # guard is what actually prevents the cross-process race.
            if (
                run.status == AIModelHealthRun.STATUS_RUNNING
                and run.started_at
                and run.started_at > now - timedelta(minutes=45)
            ):
                return False

        run.status = AIModelHealthRun.STATUS_RUNNING
        run.started_at = now
        run.finished_at = None
        run.error_message = ""
        run.save()

    try:
        handlers = get_runtime_model_handlers()
        targets = _health_check_targets(handlers)

        _refresh_progress_start(len(targets))
        completed = 0
        for target in targets:
            key = target["key"]
            title = target["title"]
            handler_info = target["handler_info"]
            detail = _check_one_model(key, title, handler_info, window_date)
            completed += 1
            _refresh_progress_tick(completed, title)
            if on_model_checked is not None:
                try:
                    on_model_checked(detail)
                except Exception:
                    logger.warning("on_model_checked callback failed for %s", key, exc_info=True)

        _maybe_autorecover_web_deepseek(handlers, window_date)
        _maybe_autorecover_kimi(handlers, window_date)

        AIModelHealthRun.objects.filter(pk=run.pk).update(
            status=AIModelHealthRun.STATUS_COMPLETED,
            finished_at=timezone.now(),
            error_message="",
        )
        _refresh_progress_finish("completed")
        return True

    except Exception as exc:
        AIModelHealthRun.objects.filter(pk=run.pk).update(
            status=AIModelHealthRun.STATUS_FAILED,
            finished_at=timezone.now(),
            error_message=str(exc)[:1000],
        )
        _refresh_progress_finish("failed")
        return False


def _has_recent_running_run(window_date):
    return AIModelHealthRun.objects.filter(
        window_date=window_date,
        status=AIModelHealthRun.STATUS_RUNNING,
        started_at__gt=timezone.now() - timedelta(minutes=45),
    ).exists()


def is_model_health_refresh_running():
    window_date = get_health_window_date()

    if _manual_refresh_started:
        return True

    return _has_recent_running_run(window_date)


def _manual_refresh_worker():
    global _manual_refresh_started

    close_old_connections()
    try:
        run_model_health_check(force=True)
    except Exception:
        logger.exception("Manual model health refresh failed")
    finally:
        close_old_connections()
        with _manual_refresh_lock:
            _manual_refresh_started = False


def trigger_model_health_refresh_async():
    global _manual_refresh_started

    # В тестах/локальном режиме self-heal на рендере страниц выключен: иначе
    # daemon-поток пишет AIModelHealthRun параллельно с TestCase (SQLite) и
    # ломает сценарии guard'а (UNIQUE constraint window_date). Ручной
    # админ-refresh идёт другим путём (run_model_health_check(force=True)).
    if os.getenv("AI_DISABLE_HEALTH_SCHEDULER", "").strip().lower() in {
        "1", "true", "yes", "on",
    }:
        return False

    window_date = get_health_window_date()
    with _manual_refresh_lock:
        if _manual_refresh_started or _has_recent_running_run(window_date):
            return False

        thread = threading.Thread(
            target=_manual_refresh_worker,
            name="ai-model-health-manual-refresh",
            daemon=True,
        )
        thread.start()
        _manual_refresh_started = True
        return True


def _seconds_until_next_4am_moscow(now=None):
    current = (now or timezone.now()).astimezone(MOSCOW_TZ)
    next_run = current.replace(hour=4, minute=0, second=0, microsecond=0)
    if current >= next_run:
        next_run += timedelta(days=1)
    return max(int((next_run - current).total_seconds()), 1)


def _recover_stale_runs():
    """Сбрасывает зависшие health run'ы при старте процесса.

    После рестарта контейнера поток health-check умирает, но статус в БД
    остаётся RUNNING — новые проверки блокируются, думая что уже идёт.
    Эта функция помечает такие run'ы как FAILED, чтобы планировщик мог
    запустить свежую проверку в текущем окне.
    """
    # 2 минуты — достаточно чтобы отличить реально идущий health-check
    # (который стартует мгновенно) от зависшего после рестарта контейнера.
    # 10 минут были слишком долгими: health-check идёт 2-6 минут, и при
    # перезапуске контейнера в середине проверки новый run блокировался
    # ещё 10 минут, хотя поток уже давно мёртв.
    threshold = timezone.now() - timedelta(minutes=2)
    stale_runs = AIModelHealthRun.objects.filter(
        status=AIModelHealthRun.STATUS_RUNNING,
        started_at__lt=threshold,
    )
    count = stale_runs.count()
    if count:
        stale_runs.update(
            status=AIModelHealthRun.STATUS_FAILED,
            finished_at=timezone.now(),
            error_message="Recovered: process restarted while run was in progress",
        )
        logger.warning("Recovered %d stale health run(s) (were stuck in RUNNING)", count)


def _scheduler_loop():
    while True:
        # Daemon threads never fire request_started/request_finished, so Django's
        # automatic connection recycling does not run here. CONN_MAX_AGE is unset
        # (default 0), so without this the thread would hold one DB connection
        # across the up-to-24h sleep; if Postgres closed the idle server-side
        # connection, the next 04:00 MSK iteration's first query would raise
        # OperationalError. Start each iteration with a fresh connection,
        # mirroring _manual_refresh_worker, and close it before sleeping.
        close_old_connections()
        try:
            run_model_health_check(force=False)
            wait_seconds = _seconds_until_next_4am_moscow()
        except Exception:
            logger.exception("Model health scheduler iteration failed")
            # DB/network can be temporarily unavailable during startup.
            # Retry sooner instead of waiting for the next daily window.
            wait_seconds = 300
        close_old_connections()
        time.sleep(wait_seconds)


def start_model_health_scheduler():
    """Запускает daemon-поток планировщика health-check (один раз за процесс).

    Перед запуском сбрасывает зависшие health run'ы (см. _recover_stale_runs),
    которые могли остаться в статусе RUNNING после рестарта контейнера.
    """
    global _scheduler_started

    with _scheduler_lock:
        if _scheduler_started:
            return

        # Сбрасываем зависшие run'ы перед стартом планировщика.
        try:
            _recover_stale_runs()
        except Exception:
            logger.warning("Failed to recover stale health runs on startup", exc_info=True)

        thread = threading.Thread(
            target=_scheduler_loop,
            name="ai-model-health-scheduler",
            daemon=True,
        )
        thread.start()
        _scheduler_started = True


def get_all_model_options():
    return [
        {"key": key, "title": registry.title(key), "capabilities": registry.capabilities(key)}
        for key in MODEL_CATALOG_KEYS
    ]


def _user_model_options_for_status():
    """Опции активных личных моделей для «Состояния моделей»."""
    from ai.services.user_models import (
        active_user_models_for_health,
        user_model_capabilities,
        user_model_health_title,
        user_model_key,
    )

    return [
        {
            "key": user_model_key(model),
            "title": user_model_health_title(model),
            "capabilities": user_model_capabilities(model),
            "implemented": IMPLEMENTED_CAPABILITIES,
            "billing": "",
        }
        for model in active_user_models_for_health()
    ]


#: Подписи тарифа для «Состояния моделей».
_BILLING_LABELS = {"free": "Бесплатная", "paid": "Платная"}


def _availability_rows_by_key(keys, window_date=None):
    ordered_keys = list(dict.fromkeys(keys))
    if not ordered_keys:
        return {}

    current_window = window_date or get_health_window_date()
    current_rows = {
        row.model_key: row
        for row in AIModelAvailability.objects.filter(
            window_date=current_window,
            model_key__in=ordered_keys,
        )
    }

    missing_keys = [key for key in ordered_keys if key not in current_rows]
    latest_rows = {}
    if missing_keys:
        # Только последнее окно по каждой отсутствующей модели: раньше тянулась
        # ВСЯ история доступности (строка на модель на окно) и в словарь попадала
        # первая — на долгоживущей БД это десятки тысяч строк ради нескольких
        # моделей. Два запроса вместо одного (агрегат + точечная выборка) —
        # переносимо на sqlite (тесты) и Postgres.
        max_dates = dict(
            AIModelAvailability.objects
            .filter(model_key__in=missing_keys)
            .values("model_key")
            .annotate(latest=Max("window_date"))
            .values_list("model_key", "latest")
        )
        if max_dates:
            cond = Q()
            for key, win_date in max_dates.items():
                cond |= Q(model_key=key, window_date=win_date)
            for row in AIModelAvailability.objects.filter(cond):
                latest_rows[row.model_key] = row

    return {
        key: current_rows.get(key) or latest_rows.get(key)
        for key in ordered_keys
    }


def get_model_status_rows():
    ordered = get_all_model_options() + _user_model_options_for_status()
    ordered_keys = [item["key"] for item in ordered]
    current_window = get_health_window_date()
    availability_rows = _availability_rows_by_key(ordered_keys, current_window)

    result = []
    for item in ordered:
        key = item["key"]
        row = availability_rows.get(key)
        is_active = bool(row and row.is_available)
        last_http_code = row.last_http_code if row else None
        billing = item["billing"] if "billing" in item else registry.billing(key)
        capabilities = item.get("capabilities")
        if capabilities is None:
            capabilities = registry.capabilities(key)
        implemented = item.get("implemented")
        if implemented is None:
            implemented = registry.implemented(key)

        result.append(
            {
                "key": key,
                "title": item["title"],
                "capabilities": capabilities,
                "implemented": implemented,
                "is_active": is_active,
                "status_label": "Активна" if is_active else "Неактивна",
                "window_date": row.window_date if row else None,
                "checked_at": row.checked_at if row else None,
                "is_current_window": bool(row and row.window_date == current_window),
                "last_http_code": last_http_code,
                "last_http_code_label": get_http_code_label(last_http_code),
                # Тариф — ТОЛЬКО для админской страницы «Состояние моделей»;
                # в пользовательский селектор и ARM-опции не попадает.
                "billing": billing,
                "billing_label": _BILLING_LABELS.get(billing, ""),
            }
        )

    return result


def get_available_model_options():
    """Возвращает список доступных моделей для текущего health-окна.

    Только для чтения: не запускает health-check. Если в текущем окне нет данных,
    берёт последнее окно с доступными моделями (fallback).

    Результат кешируется на 30 c (ключ ``ai:available_models``), чтобы не делать
    1–2 запроса к AIModelAvailability на каждый рендер страницы. Кешируется только
    непустой результат: пустой список означает сломанное health-окно и должен дойти
    до self-heal в _render_ai_page (trigger_model_health_refresh_async), поэтому
    его не кешируем. Инвалидация — сигналом post_save/post_delete на
    AIModelAvailability (ai/signals.py).
    """
    from django.core.cache import cache
    from ai.core.constants import AI_CACHE_KEY_PREFIX

    cache_key = f"{AI_CACHE_KEY_PREFIX}:available_models"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    # Скрытые из селекторов модели (сейчас таких нет) исключаются здесь
    # централизованно: «Состояние моделей» и 04:00 health-check продолжают их
    # видеть/проверять (см. HIDDEN_FROM_SELECTORS_PREFIXES ниже).
    ordered_keys = [k for k in MODEL_CATALOG_KEYS if not is_hidden_from_selectors(k)]
    titles = {key: registry.title(key) for key in ordered_keys}

    window_date = get_health_window_date()
    available_rows = {
        row.model_key: row
        for row in AIModelAvailability.objects.filter(
            window_date=window_date,
            is_available=True,
            model_key__in=ordered_keys,
        )
    }

    if not available_rows:
        fallback_date = (
            AIModelAvailability.objects.filter(
                is_available=True,
                model_key__in=ordered_keys,
            )
            .order_by("-window_date")
            .values_list("window_date", flat=True)
            .first()
        )
        if fallback_date:
            available_rows = {
                row.model_key: row
                for row in AIModelAvailability.objects.filter(
                    window_date=fallback_date,
                    is_available=True,
                    model_key__in=ordered_keys,
                )
            }

    candidate_keys = [key for key in ordered_keys if key in available_rows]
    availability_rows = _availability_rows_by_key(candidate_keys, window_date)

    result = [
        {
            "key": key,
            "title": titles[key],
            "capabilities": registry.capabilities(key),
            "is_active": bool(
                availability_rows.get(key)
                and availability_rows[key].is_available
            ),
        }
        for key in candidate_keys
    ]
    # Статистика прогонов /arm/solve/ (среднее время, % решённых) — для
    # порядка и цифр селектора моделей. Читается ГЛОБАЛЬНЫЙ агрегат
    # языковые scoped-строки по всем языкам (get_model_stats_map без скоупа).
    # Обогащаем ДО cache.set: Redis-копии из кеша мутировать
    # нельзя (cache.get возвращает десериализованную копию).
    if result:
        from ai.services.model_stats import get_model_stats_map

        stats = get_model_stats_map([opt["key"] for opt in result])
        for opt in result:
            opt.update(stats.get(opt["key"], {}))
        cache.set(cache_key, result, 30)  # 30 c
    return result


# Префиксы ключей моделей, допущенных к /arm/solve/: Web-бот-пулы, Ollama и
# OpenRouter (OR_* — чтобы собирать статистику и по бесплатным моделям). У OR
# жёсткий max_tokens (8000) — длинный код может обрезаться, это осознанно:
# неудачи попадут в статистику моделей. Groq исключён (дневные лимиты).
ARM_SOLVE_MODEL_PREFIXES = ("Web_", "Ollama_", "OR_")

# Модели, скрытые из селекторов вовсе (каталог/health-check/«Состояние моделей»
# остаются): на 2026-11 пусто.
HIDDEN_FROM_SELECTORS_PREFIXES = ()


def is_hidden_from_selectors(key):
    """Скрыта ли модель из селекторов чата/ARM (сейчас — ни одна)."""
    return bool(key) and key.startswith(HIDDEN_FROM_SELECTORS_PREFIXES)


def is_arm_solve_model(key):
    """Допущена ли модель к /arm/solve/ (Web_*, Ollama_*, OR_*)."""
    return bool(key) and key.startswith(ARM_SOLVE_MODEL_PREFIXES)


def get_arm_solve_model_options():
    """Все модели каталога, допущенные к /arm/solve/ (Web_*, Ollama_*, OR_*).

    Список больше НЕ режется по «is_available» последнего health-окна: новая
    модель каталога иначе не видна до первой проверки (окно раз в сутки,
    см. баг с deepseek-v4.1-flash:1214-cloud), а решение «брать ли сомнительную
    модель» и так принимает запускающий галочками. Runner (start_batch_solve_run)
    валидирует ключи тем же правилом is_arm_solve_model — теперь форма и
    раннер согласованы. Статус последнего окна прикладывается пометкой:
    «неактивна» (проверена и недоступна) / «не проверена» (нет данных за окно).
    Порядок: доступные первыми, далее по алфавиту. Чтение только из БД,
    health-check не запускает.
    """
    ordered_keys = [
        k for k in MODEL_CATALOG_KEYS
        if is_arm_solve_model(k) and not is_hidden_from_selectors(k)
    ]
    titles = {key: registry.title(key) for key in ordered_keys}
    checked = {
        row.model_key: row.is_available
        for row in AIModelAvailability.objects.filter(
            window_date=get_health_window_date(),
            model_key__in=ordered_keys,
        )
    }
    options = [
        {
            "key": key,
            "title": titles[key],
            "capabilities": registry.capabilities(key),
            "is_available": checked.get(key, False),
            "availability_note": (
                "" if checked.get(key)
                else ("неактивна" if key in checked else "не проверена")
            ),
        }
        for key in ordered_keys
    ]
    options.sort(key=lambda opt: (not opt["is_available"], opt["title"].lower()))
    return options
