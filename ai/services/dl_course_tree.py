"""Дерево задач курса DL с кэшированием — общий владелец.

Используется страницей «Пакетное решение» (ARM) и «Пакетным поиском ошибок»:
обеим нужен один и тот же вложенный список папок/задач курса.

Логика:
* Redis-кэш по course_id (TTL 30 минут) — дерево меняется редко;
* бессрочная «несвежая» копия в Redis + ``AICourseTreeCache`` в БД — у
  пользователей без прав DL на чтение дерева это единственный источник
  (DL отвечает 403), а БД-копия переживает очистку Redis;
* при ``DLApiError`` отдаём stale-копию, иначе — понятную ошибку.

Функция НЕ форматирует HTTP-ответ: вьюхи берут ``tree``/``task_count`` и
решают, как их отдать (JSON-контракты у ARM и лаборатории разные).
"""

from __future__ import annotations

import logging

from django.core.cache import cache

from ai.integrations import dl_api_client
from ai.core.constants import AI_CACHE_KEY_PREFIX

logger = logging.getLogger(__name__)

DL_TREE_CACHE_TTL = 30 * 60


class DlCourseTreeError(Exception):
    """Ошибка загрузки дерева, пригодная для показа пользователю.

    ``status_code`` — HTTP-статус для JSON-ответа (400 — ошибка данных/DL,
    500 — неожиданный сбой).
    """

    def __init__(self, message: str, *, status_code: int = 400, hint: str = ""):
        super().__init__(message)
        self.message = message
        self.status_code = status_code
        self.hint = hint

    @property
    def display_message(self) -> str:
        return f"{self.message}{self.hint}"


def _enrich_node(node):
    """Помечает листья-задачи полями-заглушками.

    Условия задач НЕ запрашиваются: серия get-task-info на большое дерево
    занимает минуты. Условие подтягивается по требованию при старте прогона.
    """
    if not isinstance(node, dict):
        return node
    node["statement"] = ""
    node["task_id"] = 0
    node["has_statement"] = False
    children = node.get("children")
    if children:
        node["children"] = [_enrich_node(child) for child in children]
    return node


def _count_tasks(nodes) -> int:
    total = 0
    for node in nodes:
        if not isinstance(node, dict):
            continue
        if not node.get("isFolder", False):
            total += 1
        children = node.get("children")
        if children:
            total += _count_tasks(children)
    return total


def _cached_payload(course_id: int) -> dict | None:
    cached = cache.get(f"{AI_CACHE_KEY_PREFIX}:dl_tree:{course_id}")
    if not cached:
        return None
    # Подстраховка переходного периода: бессрочную копию заводим и из свежего
    # кэша, чтобы 403-пользователи не ждали загрузки дерева оператором.
    stale_key = f"{AI_CACHE_KEY_PREFIX}:dl_tree_stale:{course_id}"
    if not cache.get(stale_key):
        cache.set(stale_key, cached, timeout=None)
    return cached


def _stale_payload(course_id: int) -> dict | None:
    stale = cache.get(f"{AI_CACHE_KEY_PREFIX}:dl_tree_stale:{course_id}")
    if stale:
        return stale
    try:
        from ..models import AICourseTreeCache

        db_tree = AICourseTreeCache.objects.filter(course_id=course_id).first()
        if db_tree and db_tree.tree:
            stale = {"tree": db_tree.tree, "task_count": db_tree.task_count}
            cache.set(
                f"{AI_CACHE_KEY_PREFIX}:dl_tree_stale:{course_id}",
                stale,
                timeout=None,
            )
            return stale
    except Exception:  # noqa: BLE001 — кэш не должен ломать загрузку
        logger.warning("Не удалось прочитать дерево курса %s из БД",
                       course_id, exc_info=True)
    return None


def _store(course_id: int, tree: list, task_count: int) -> dict:
    payload = {"tree": tree, "task_count": task_count}
    cache.set(
        f"{AI_CACHE_KEY_PREFIX}:dl_tree:{course_id}", payload,
        timeout=DL_TREE_CACHE_TTL,
    )
    cache.set(
        f"{AI_CACHE_KEY_PREFIX}:dl_tree_stale:{course_id}", payload,
        timeout=None,
    )
    try:
        from ..models import AICourseTreeCache

        AICourseTreeCache.objects.update_or_create(
            course_id=course_id,
            defaults={"tree": tree, "task_count": task_count},
        )
    except Exception:  # noqa: BLE001 — кэш не должен ломать загрузку
        logger.warning("Не удалось сохранить дерево курса %s в БД",
                       course_id, exc_info=True)
    return payload


def load_course_tree(*, session_id: str, course_id: int) -> dict:
    """Вернуть ``{"tree", "task_count", "stale"}`` для курса DL.

    ``course_id == 0`` — соглашение «пусто»: пустое дерево без обращения к DL.
    """
    if not course_id:
        raise DlCourseTreeError("Укажите курс DL.")
    try:
        course_id = int(course_id)
    except (TypeError, ValueError) as exc:
        raise DlCourseTreeError("Некорректный id курса DL.") from exc

    if course_id == 0:
        return {"tree": [], "task_count": 0, "stale": False}

    cached = _cached_payload(course_id)
    if cached:
        return {**cached, "stale": False}

    if not session_id:
        raise DlCourseTreeError(
            "Нет DLSID — требуется авторизация на dl.gsu.by."
        )

    try:
        course_resp = dl_api_client.fetch_course_nodes(session_id, course_id)
        root_node_id = course_resp.get("tasksRootId")
        if not root_node_id:
            raise DlCourseTreeError(
                "Не удалось получить tasksRootId для курса."
            )
        tree_resp = dl_api_client.fetch_node_tree(
            session_id, root_node_id, course_id=course_id,
        )
        tree = tree_resp.get("tree", [])
        if not tree:
            raise DlCourseTreeError("Дерево пусто.")
        enriched_tree = [_enrich_node(node) for node in tree]
        task_count = _count_tasks(enriched_tree)
        payload = _store(course_id, enriched_tree, task_count)
        return {**payload, "stale": False}
    except dl_api_client.DLApiError as exc:
        stale = _stale_payload(course_id)
        if stale:
            return {**stale, "stale": True}
        hint = ""
        text = str(exc)
        if (
            "запрещён" in text
            or "запрещен" in text
            or "permission" in text.lower()
        ):
            hint = (
                " · Зайдите на dl.gsu.by в курс (откройте любую его задачу), "
                "чтобы DL-сессия активировала курс, и повторите загрузку. "
                "После одной успешной загрузки дерево сохраняется и "
                "становится доступно всем."
            )
        raise DlCourseTreeError(
            f"Ошибка DL API: {exc}", hint=hint,
        ) from exc
