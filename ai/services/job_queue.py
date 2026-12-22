"""Общая Redis-очередь фоновых прогонов (prompt lab, ARM).

Web-процесс только ставит задание в очередь и отдаёт UI run_id; тяжёлую
работу выполняет отдельный worker-контейнер. Это разгружает Daphne и
переживает рестарт web.

Очередь сделана на ``BRPOPLPUSH``: задание сначала переносится в
``processing``-список и удаляется оттуда только после ``ack``. Если worker
упал, при следующем старте ``requeue_processing`` вернёт незавершённые
задания в очередь.

Очередь живёт в Redis Channels (без maxmemory/LRU): в кэш-Redis стоит
allkeys-lru, и задание могло бы быть вытеснено под давлением.
"""

from __future__ import annotations

import json
import logging

from django.conf import settings

logger = logging.getLogger(__name__)

WORKER_ALIVE_TTL = 90
DEFAULT_QUEUE = "prompt_lab"


def _keys(queue: str = DEFAULT_QUEUE) -> tuple[str, str, str]:
    queue = (queue or DEFAULT_QUEUE).strip() or DEFAULT_QUEUE
    return (
        f"ai:{queue}:queue",
        f"ai:{queue}:processing",
        f"ai:{queue}:worker:alive",
    )


def _client():
    from redis import Redis

    url = (
        getattr(settings, "CHANNELS_REDIS_URL", "")
        or getattr(settings, "REDIS_URL", "")
        or ""
    )
    if not url:
        return None
    return Redis.from_url(url, decode_responses=True)


def mark_worker_alive(queue: str = DEFAULT_QUEUE) -> None:
    """Heartbeat worker-контейнера (TTL); web по нему выбирает исполнителя."""
    client = _client()
    if client is None:
        return
    _queue, _processing, alive_key = _keys(queue)
    try:
        client.set(alive_key, "1", ex=WORKER_ALIVE_TTL)
    except Exception:  # noqa: BLE001
        logger.exception("Очередь %s: не удалось обновить heartbeat worker", queue)


def worker_alive(queue: str = DEFAULT_QUEUE) -> bool:
    """Есть ли живой worker (иначе web выполнит прогон inline)."""
    client = _client()
    if client is None:
        return False
    _queue, _processing, alive_key = _keys(queue)
    try:
        return bool(client.exists(alive_key))
    except Exception:  # noqa: BLE001
        return False


def enqueue(payload: dict, queue: str = DEFAULT_QUEUE) -> bool:
    """Поставить задание в очередь; False — Redis недоступен."""
    client = _client()
    if client is None:
        return False
    queue_key, _processing, _alive = _keys(queue)
    try:
        client.lpush(queue_key, json.dumps(payload, ensure_ascii=False))
        return True
    except Exception:  # noqa: BLE001 — очередь не должна ронять старт
        logger.exception("Очередь %s: не удалось поставить задание", queue)
        return False


def reserve(timeout: int = 5, queue: str = DEFAULT_QUEUE) -> tuple[str, dict] | None:
    """Взять задание (перенос в processing); None — очередь пуста/Redis нет."""
    client = _client()
    if client is None:
        return None
    queue_key, processing_key, _alive = _keys(queue)
    try:
        raw = client.brpoplpush(queue_key, processing_key, timeout=timeout)
    except Exception:  # noqa: BLE001 — Redis недоступен/сеть: worker продолжит цикл
        logger.exception("Очередь %s: не удалось прочитать", queue)
        return None
    if not raw:
        return None
    try:
        payload = json.loads(raw)
    except (TypeError, ValueError):
        payload = None
    if not isinstance(payload, dict):
        logger.error("Очередь %s: битое задание: %s", queue, raw[:200])
        try:
            client.lrem(processing_key, 1, raw)
        except Exception:  # noqa: BLE001
            pass
        return None
    return raw, payload


def ack(raw: str, queue: str = DEFAULT_QUEUE) -> None:
    client = _client()
    if client is None:
        return
    _queue_key, processing_key, _alive = _keys(queue)
    try:
        client.lrem(processing_key, 1, raw)
    except Exception:  # noqa: BLE001
        logger.exception("Очередь %s: не удалось подтвердить задание", queue)


def queued_ids(queue: str = DEFAULT_QUEUE) -> set[str] | None:
    """``run_id`` заданий, которые ещё лежат в queue или processing.

    ``None`` — Redis недоступен/не настроен: реапер не должен считать прогоны
    потерянными по неполным данным. Нужен реаперу потерянных worker-прогонов.
    """
    client = _client()
    if client is None:
        return None
    queue_key, processing_key, _alive = _keys(queue)
    ids: set[str] = set()
    try:
        for raw in client.lrange(queue_key, 0, -1) + client.lrange(
            processing_key, 0, -1,
        ):
            try:
                payload = json.loads(raw)
            except (TypeError, ValueError):
                continue
            if not isinstance(payload, dict):
                continue
            run_id = str(payload.get("run_id") or "").strip()
            if run_id:
                ids.add(run_id)
    except Exception:  # noqa: BLE001 — Redis недоступен: не трогаем прогоны
        logger.exception("Очередь %s: не удалось прочитать задания", queue)
        return None
    return ids


def requeue_processing(queue: str = DEFAULT_QUEUE) -> int:
    """Вернуть незавершённые задания из processing в очередь (старт worker)."""
    client = _client()
    if client is None:
        return 0
    queue_key, processing_key, _alive = _keys(queue)
    moved = 0
    try:
        while True:
            raw = client.rpoplpush(processing_key, queue_key)
            if not raw:
                break
            moved += 1
    except Exception:  # noqa: BLE001
        logger.exception("Очередь %s: не удалось восстановить processing", queue)
    return moved
