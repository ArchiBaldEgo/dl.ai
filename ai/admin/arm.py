"""ARM (AI Run Manager) — admin views для запуска и мониторинга тестирования моделей.

Содержит views для:
- Batch solve («Пакетное решение»): запуск набора задач × набор моделей
  с проверкой через DL API.
- Статус прогонов (polling для фронтенда).

Старый ARM-скрипт «В чём ошибка» (/ai/admin/arm/find-error/) удалён;
новый будет сделан отдельно (раннер single-run в arm_runner.py сохранён).
"""

import json
import logging
import re
import time

from .site import ai_admin_site

logger = logging.getLogger(__name__)
from django.core.cache import cache
from django.http import HttpResponse, HttpResponseForbidden, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404
from django.template.response import TemplateResponse

from ..arm_runner import (
    cancel_arm_run,
    get_arm_run_snapshot,
    get_latest_batch_run_snapshot,
    pause_arm_run,
    request_prompt_debug_skip,
    resume_arm_run,
    start_batch_rerun_pairs,
    start_batch_solve_run,
)
from ..services.dl_test_data import fetch_failed_test_data, parse_dl_test_data
from ..dl_api_client import dl_failed_test_number_from_comment
from ..model_health import (
    get_arm_solve_model_options,
    get_health_window_date,
)
from ..models import (
    AIModelTestResult,
    ArmPromptBinding,
    ProgrammingLanguage,
    Prompt,
    Task,
    Topic,
)
from ..http_utils import resolve_dl_session_id
from ..serializers import (
    arm_prompt_binding as serialize_arm_prompt_binding,
    topic as serialize_topic,
)
from ..services.task_registry import (
    EXTENSION_TO_LANG,
    _guess_extension,
    extension_to_language_ids,
    solve_language_options,
)
from ..services.task_language_status import (
    REFRESH_MAX_NODES,
    TaskStatusRefreshError,
    latest_refreshed_at,
    refresh_statuses,
    statuses_for_nodes,
)
from ..constants import AI_CACHE_KEY_PREFIX, DL_DEFAULT_COURSE_ID
from .permissions import can_access_arm, can_edit_prompt, is_superuser_user

# TTL кэша дерева задач курса в Redis (см. admin_arm_solve_load_tree_view).
_DL_TREE_CACHE_TTL = 30 * 60

# Жёсткий потолок окна raw_response за один запрос body-эндпоинта (символов):
# чанковая загрузка больших ответов (обрезанные пары — десятки КБ текста).
_BODY_RAW_CHUNK_MAX = 60000

# «Отладка промтов»: попыток на пару (включая первую) по умолчанию и пределы
# значения в форме запуска. Лимит режет стоимость прогона: каждая попытка —
# это DL-тест + вызов модели-редактора. 0 — БЕЗ ограничения: пара долбится,
# пока не решится или пока пользователь не нажмёт «Далее» на странице прогона.
PROMPT_DEBUG_DEFAULT_ATTEMPTS = 5
PROMPT_DEBUG_MIN_ATTEMPTS = 0
PROMPT_DEBUG_MAX_ATTEMPTS = 10

PROMPT_DEBUG_RUN_TYPE = "prompt_debug"
PROMPT_DEBUG_MODE_LABEL = "Отладка промтов"


def _resolve_session_id(request):
    """Resolve the caller's DL session id (DLSID flow), mirroring get_task_info_view."""
    session_id = request.session.get("external_session_id", "").strip()
    if not session_id:
        session_id = resolve_dl_session_id(request)
    return session_id


def _resolve_active_course_id_for_session(session_id):
    """Вернуть активный курс пользователя из DL сессии (по sessionId).

    Вызывает get-user-info с DLSID. Если courseID > 0 — возвращает его.
    Если courseID = 0 — пытается активировать последний известный курс
    (из последнего batch-прогона или дефолт 1450) через ensure_course_session,
    затем снова запрашивает get-user-info.

    Возвращает (course_id, error_message). course_id=None если курс не
    удалось определить. Используется как ARM-страницей, так и send_solution_view
    (единая логика резолва courseId для REST send-solution).
    """
    from ..external_auth import fetch_external_user_info
    from ..dl_api_client import ensure_course_session
    from ..models import AIModelTestRun

    if not session_id:
        return None, "Нет DLSID — требуется авторизация на dl.gsu.by."

    try:
        info = fetch_external_user_info(session_id)
    except Exception as exc:
        return None, f"Не удалось получить информацию о пользователе: {exc}"

    course_id = info.get("courseID") or 0
    if course_id:
        return course_id, ""

    # courseID=0 — попробуем активировать последний известный курс.
    # Берём course_id из последнего успешного batch-прогона любого пользователя
    # (дерево задач одного курса стабильно), или дефолт 1450.
    last_run = (
        AIModelTestRun.objects.filter(run_type="batch")
        .exclude(results__task__node_id__isnull=True)
        .order_by("-id")
        .first()
    )
    fallback_course_id = DL_DEFAULT_COURSE_ID

    # Пытаемся активировать курс 1450 (fallback) через ensure_course_session.
    # Нужен node_id — берём из последнего прогона или дефолт 2606747.
    # ОДИН запрос на первый результат прогона (было три: exists() + first()
    # + повтор exists()/first() в том же блоке — одинаково).
    fallback_node_id = 2606747
    if last_run:
        first_result = last_run.results.select_related("task").first()
        if first_result and first_result.task and first_result.task.node_id:
            fallback_node_id = first_result.task.node_id

    ensure_course_session(session_id, fallback_course_id, fallback_node_id)

    # Снова проверяем courseID.
    try:
        info2 = fetch_external_user_info(session_id)
        course_id = info2.get("courseID") or 0
        if course_id:
            return course_id, ""
    except Exception:
        pass

    return fallback_course_id, ""


def _resolve_active_course_id(request):
    """Активный курс пользователя для страницы ARM и send-solution.

    Порядок (дешёвое → дорогое):
    1. ``courseID`` из user_info, который middleware уже подтвердил у DL
       (сессионный кэш, ``AI_AUTH_CACHE_TTL``) — HTTP не нужен;
    2. кэш результата на 300 с по DLSID: повторные заходы на /arm/solve/ и
       правки формы не ходят в DL каждый раз. Ошибки не кэшируются — следующий
       заход попробует снова.
    """
    info = getattr(request, "user_info", None)
    if not isinstance(info, dict) and hasattr(request, "session"):
        info = request.session.get("external_user_info")
    if isinstance(info, dict) and info.get("courseID"):
        return info.get("courseID"), ""

    session_id = _resolve_session_id(request)
    if not session_id:
        return _resolve_active_course_id_for_session(session_id)

    import hashlib

    from django.core.cache import cache

    from ..services.cache_epochs import cached_call

    # Ключ — хеш DLSID: сам cookie в ключах кэша (Redis) хранить незачем.
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:32]
    key = f"{AI_CACHE_KEY_PREFIX}:arm_active_course:{digest}"
    course_id, error = cached_call(
        key,
        lambda: _resolve_active_course_id_for_session(session_id),
        300,
    )
    if error:
        cache.delete(key)
    return course_id, error


def _fetch_delta_options() -> list[dict]:
    """Список тестирующих машин (Дельт) для селекта в форме запуска ARM.

    Источник — DL (GET /restapi/get-deltas, открытый эндпоинт, авторизация не
    нужна). Ответ кэшируется в django-cache на 5 минут: список машин меняется
    редко, а страница ARM открывается часто. Если DL недоступен — пустой
    список (форма работает как раньше: машину назначает DL сам).
    """
    cache_key = f"{AI_CACHE_KEY_PREFIX}:dl_deltas"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    from ..dl_api_client import fetch_deltas

    options = fetch_deltas()
    cache.set(cache_key, options, 300)
    return options


# ---------------------------------------------------------------------------
# Batch-solve ARM: load tasks from DL tree, send each model the statement,
# test the code via DL (send-solution / get-solution-result).
# ---------------------------------------------------------------------------

def _resolve_solve_language(language_id, file_extension):
    """Резолв языка программирования для старта /arm/solve/.

    Возвращает ``(prog_lang_id, prog_lang_name, file_extension, error)``.
    Основной путь: язык выбран в селекторе (``solve_language_options``) →
    расширение выводится из его имени через ``_guess_extension``. Легаси-путь:
    пришло только расширение → имя языка из ``EXTENSION_TO_LANG``. Ошибка —
    если ни язык, ни расширение определить не удалось.
    """
    file_extension = (file_extension or "").strip()
    if language_id:
        pl = ProgrammingLanguage.objects.filter(id=language_id).first()
        if pl is not None:
            ext = _guess_extension(pl.language_name)
            if ext or file_extension:
                return pl.id, pl.language_name, ext or file_extension, ""
    if file_extension:
        lang_ids = extension_to_language_ids(file_extension)
        prog_lang_id = next(iter(lang_ids), None) if lang_ids else None
        return prog_lang_id, EXTENSION_TO_LANG.get(file_extension, ""), file_extension, ""
    return None, "", "", "Не выбран язык программирования."


def admin_arm_solve_view(request):
    """ARM: Пакетное решение (run_type=batch)."""
    return _render_arm_solve_page(request, run_type="batch")


def admin_arm_prompt_debug_view(request):
    """ARM: Отладка промтов (run_type=prompt_debug) — общая форма, другой режим."""
    return _render_arm_solve_page(request, run_type="prompt_debug")


def _render_arm_solve_page(request, *, run_type):
    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")
    is_prompt_debug = run_type == "prompt_debug"

    active_run_id = (request.GET.get("run_id") or "").strip()
    active_run_snapshot = None
    results = []
    report = None
    error_message = ""
    is_previous_run = False

    if active_run_id:
        active_run_snapshot = get_arm_run_snapshot(active_run_id, light_results=True)
        if active_run_snapshot:
            results = active_run_snapshot.get("results") or []
            report = active_run_snapshot.get("report")
            if active_run_snapshot.get("status") == "failed":
                error_message = active_run_snapshot.get("error_message") or "Batch solve завершился с ошибкой"
        else:
            error_message = "Процесс не найден или уже завершен"
    else:
        # Без ?run_id= показываем последний batch-прогон пользователя
        # («таблица с прошлого запуска»). Форма при этом восстанавливается
        # из localStorage, а не из run_params этого прогона.
        # Снапшот лёгкий (без raw_response/code — lazy_body): большой прогон
        # это десятки МБ текста, иначе страница грузится катастрофически долго.
        active_run_snapshot = get_latest_batch_run_snapshot(
            request.user.id, light_results=True, run_type=run_type,
        )
        if active_run_snapshot:
            is_previous_run = True
            results = active_run_snapshot.get("results") or []
            report = active_run_snapshot.get("report")
            if active_run_snapshot.get("status") == "failed":
                error_message = active_run_snapshot.get("error_message") or "Batch solve завершился с ошибкой"

    # Определяем активный курс пользователя автоматически (без ручного ввода).
    active_course_id, course_error = _resolve_active_course_id(request)
    if course_error and not error_message:
        error_message = course_error

    from ..http_utils import safe_relative_url
    arm_back_url = safe_relative_url(request.session.get("ai_testpanel_back_url"), "/")

    # Селектор «Язык программирования»: расширение выводится из языка
    # автоматически (readonly). Темы фильтруются на клиенте по языку.
    language_options = solve_language_options()
    topics = [
        serialize_topic(t, "Русский")
        for t in Topic.objects.select_related("programming_language").all()
    ]

    # Привязки «промпт по умолчанию» (Инструменты → Промпты по умолчанию):
    # промпт берётся только из привязки по выбранной теме, ручного выбора нет.
    prompt_bindings = [
        serialize_arm_prompt_binding(b) for b in ArmPromptBinding.objects.select_related("prompt")
    ]

    # Список промптов режима «Реши задачу» для ручного выбора на странице.
    # Промпты — студенческий контент: тот же контракт, что у chat-facing
    # get_prompts — здесь выбор не режется никаким ACL.
    # language_name — для промптов «на весь язык» (без темы).
    prompt_options = [
        {
            "id": p.pk,
            "name": p.prompt_name_ru or f"Промпт #{p.pk}",
            "topic_id": p.topic_id,
            "topic_name": p.topic.topic_name_ru if p.topic else "",
            # Язык промпта — прямой или через тему (клиентский фильтр селектора:
            # выбрали язык(и) → в списке только их промпты).
            "language_id": (
                p.programming_language_id
                if p.programming_language_id
                else (p.topic.programming_language_id if p.topic else None)
            ),
            "language_name": (
                p.programming_language.language_name if p.programming_language
                else (p.topic.programming_language.language_name if p.topic and p.topic.programming_language else "")
            ),
        }
        for p in Prompt.objects.select_related(
            "topic", "topic__programming_language", "programming_language",
        ).only(
            # Тексты промптов здесь не нужны — только подписи селектора.
            # Без .only() страница тянула полные prompt_text_* всех
            # solve-промптов (десятки КБ каждая) на каждый заход.
            "id", "prompt_name_ru", "topic_id", "programming_language_id",
            "topic__topic_name_ru", "topic__programming_language_id",
            "topic__programming_language__language_name",
            "programming_language__language_name",
        ).filter(
            mode=Prompt.MODE_SOLVE
        ).order_by("topic__topic_name_ru", "prompt_name_ru")
    ]

    # Тестирующие машины (Дельты) — выбор в форме запуска. Список приходит из
    # DL (GET /restapi/get-deltas, открытый эндпоинт). Если список не пришёл —
    # форма работает как раньше (машину назначает DL автоматически).
    delta_options = _fetch_delta_options()

    context = {
        **ai_admin_site.each_context(request),
        "title": "ARM: Отладка промтов" if is_prompt_debug else "ARM: Пакетное решение",
        # Режим страницы: шаблон/JS ветвятся по нему (общая форма).
        "arm_mode": "prompt_debug" if is_prompt_debug else "batch",
        # Значение по умолчанию поля «Попыток на пару» (включая первую).
        "prompt_debug_attempts": PROMPT_DEBUG_DEFAULT_ATTEMPTS,
        "prompt_debug_attempts_min": PROMPT_DEBUG_MIN_ATTEMPTS,
        "prompt_debug_attempts_max": PROMPT_DEBUG_MAX_ATTEMPTS,
        "health_window_date": get_health_window_date().strftime("%d.%m.%Y"),
        "arm_back_url": arm_back_url,
        "model_options": get_arm_solve_model_options(),
        "arm_prompt_bindings": prompt_bindings,
        "prompt_options": prompt_options,
        "language_options": language_options,
        "topics": topics,
        "delta_options": delta_options,
        # Дерево/статус/отмена/тело результата — общие эндпоинты по run_id
        # (страницы различаются только стартом и собственным списком прогонов).
        "arm_solve_tree_url": "/ai/admin/arm/solve/load-tree/",
        # Статусы задач по языку: чтение флагов из БД и прогон по DL
        # (/get-solutions). URL-ы отдаются через json_script — в JS нет хардкода.
        "arm_solve_task_status_url": "/ai/admin/arm/solve/task-statuses/",
        "arm_solve_refresh_status_url": "/ai/admin/arm/solve/refresh-task-statuses/",
        "results": results,
        "report": report,
        "error_message": error_message,
        "arm_solve_start_url": (
            "/ai/admin/arm/prompt-debug/start/"
            if is_prompt_debug else "/ai/admin/arm/solve/start/"
        ),
        "arm_solve_status_url": "/ai/admin/arm/solve/status/",
        # Кнопка «Далее» (только «Отладка промтов»): пропустить зацикленную
        # пару и перейти к следующей задаче.
        "arm_prompt_debug_skip_url": "/ai/admin/arm/prompt-debug/skip/",
        "active_run_id": active_run_id,
        "active_run_snapshot": active_run_snapshot or {},
        "is_previous_run": is_previous_run,
        "active_course_id": active_course_id or 0,
    }
    return TemplateResponse(request, "admin/ai/arm_solve.html", context)


def admin_arm_solve_load_tree_view(request):
    """Load tasks from a DL course tree (nested, not flattened).

    Accepts course_id (required). Calls get-course-node to find tasksRootId,
    then get-node-tree to fetch the full nested tree. Returns the tree as-is
    (folders + tasks), enriching only leaf task nodes with get-task-info
    (statement, taskId) — best-effort, failures are skipped silently.
    """
    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")

    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    import json as _json
    # Accept both JSON body and form-urlencoded data.
    body = {}
    try:
        body = _json.loads(request.body or b"{}")
    except (ValueError, _json.JSONDecodeError):
        body = {}

    course_id = body.get("course_id") or request.POST.get("course_id")
    try:
        course_id = int(course_id) if course_id else None
    except (ValueError, TypeError):
        course_id = None

    if course_id is None:
        return JsonResponse({"ok": False, "message": "Укажите course_id"}, status=400)

    # 0 = пусто: дерево не грузим, кэш не трогаем (соглашение /arm/solve/).
    if course_id == 0:
        return JsonResponse({"ok": True, "tree": [], "task_count": 0})

    # Дерево курса стабильно — кэшируем в Redis по course_id, чтобы не бить в DL
    # API при каждом открытии. Переключение course_id → другой ключ (старый
    # остаётся до TTL); инвалидация — по TTL. DLSID нужен только для промаха.
    # Рядом держим БЕССРОЧНУЮ «несвежую» копию (dl_tree_stale): у обычных
    # пользователей (prompt_developer с студенческим DLSID) DL отдаёт 403 на
    # get-course-node/get-node-tree — им отдаём последнее дерево, которое
    # удалось загрузить любому пользователю с правами (оператор грузит дерево
    # один раз, дальше оно доступно всем).
    tree_cache_key = f"{AI_CACHE_KEY_PREFIX}:dl_tree:{course_id}"
    tree_cache_key_stale = f"{AI_CACHE_KEY_PREFIX}:dl_tree_stale:{course_id}"
    cached = cache.get(tree_cache_key)
    if cached:
        # Подстраховка переходного периода (после выката): бессрочную копию
        # заводим и из свежего кэша, чтобы 403-юзеры не ждали перезагрузки
        # дерева оператором после истечения старого TTL.
        if not cache.get(tree_cache_key_stale):
            cache.set(tree_cache_key_stale, cached, timeout=None)
        return JsonResponse({
            "ok": True,
            "tree": cached["tree"],
            "task_count": cached["task_count"],
        })

    session_id = _resolve_session_id(request)
    if not session_id:
        return JsonResponse(
            {"ok": False, "message": "Нет DLSID — требуется авторизация на dl.gsu.by."},
            status=400,
        )

    from ..dl_api_client import (
        DLApiError,
        fetch_course_nodes,
        fetch_node_tree,
    )

    def _enrich_node(node):
        """Recursively mark task leaves. Statements are NOT fetched here —
        loading 277 get-task-info requests serially takes minutes and times
        out. The statement/taskId are fetched on-demand in ensure_task when
        the batch run starts. Here we only set placeholder fields so the UI
        can render badges without a statement.
        """
        if not isinstance(node, dict):
            return node
        is_folder = node.get("isFolder", False)
        if not is_folder:
            node["statement"] = ""
            node["task_id"] = 0
            node["has_statement"] = False
        else:
            node["statement"] = ""
            node["task_id"] = 0
            node["has_statement"] = False
        children = node.get("children")
        if children:
            node["children"] = [_enrich_node(c) for c in children]
        return node

    def _count_tasks(nodes):
        total = 0
        for n in nodes:
            if not isinstance(n, dict):
                continue
            if not n.get("isFolder", False):
                total += 1
            children = n.get("children")
            if children:
                total += _count_tasks(children)
        return total

    try:
        # Get tasksRootId from course.
        course_resp = fetch_course_nodes(session_id, course_id)
        root_node_id = course_resp.get("tasksRootId")
        if not root_node_id:
            return JsonResponse(
                {"ok": False, "message": "Не удалось получить tasksRootId для курса."},
                status=400,
            )

        # Fetch the full nested tree.
        tree_resp = fetch_node_tree(session_id, root_node_id, course_id=course_id)
        tree = tree_resp.get("tree", [])

        if not tree:
            return JsonResponse(
                {"ok": False, "message": "Дерево пусто."},
                status=400,
            )

        # Enrich task leaves with get-task-info (best-effort).
        enriched_tree = [_enrich_node(n) for n in tree]
        task_count = _count_tasks(enriched_tree)

        # Кэшируем только непустое дерево (пустое оставляем без кэша, чтобы
        # повторный запрос мог пере-проверить — вдруг курс обновился).
        if enriched_tree:
            cache.set(tree_cache_key, {"tree": enriched_tree, "task_count": task_count},
                      timeout=_DL_TREE_CACHE_TTL)
            # Бессрочные резервные копии: у пользователей без прав на DL-дерево
            # это единственный источник после истечения свежего TTL. Redis —
            # на случай TTL; БД (AICourseTreeCache) — на случай очистки Redis:
            # после одной успешной загрузки дерево доступно всем всегда.
            cache.set(tree_cache_key_stale,
                      {"tree": enriched_tree, "task_count": task_count}, timeout=None)
            try:
                from ..models import AICourseTreeCache
                AICourseTreeCache.objects.update_or_create(
                    course_id=course_id,
                    defaults={"tree": enriched_tree, "task_count": task_count},
                )
            except Exception:
                logger.warning("Не удалось сохранить дерево курса %s в БД",
                               course_id, exc_info=True)

        return JsonResponse({
            "ok": True,
            "tree": enriched_tree,
            "task_count": task_count,
        })

    except DLApiError as exc:
        # DL отказал (403 «Доступ запрещён» у пользователей без активного
        # курса в DL-сессии, 401, недоступность) — отдаём резервную копию
        # дерева: сначала бессрочную Redis-копию, затем сохранённую в БД
        # (переживает очистку Redis). Прогон по сохранённым задачам не должен
        # блокироваться правами DL на чтение дерева.
        stale = cache.get(tree_cache_key_stale)
        if not stale:
            try:
                from ..models import AICourseTreeCache
                db_tree = AICourseTreeCache.objects.filter(course_id=course_id).first()
                if db_tree and db_tree.tree:
                    stale = {"tree": db_tree.tree, "task_count": db_tree.task_count}
                    # Реанимируем и Redis-копию — до очередного успеха DL.
                    cache.set(tree_cache_key_stale, stale, timeout=None)
            except Exception:
                logger.warning("Не удалось прочитать дерево курса %s из БД",
                               course_id, exc_info=True)
        if stale:
            return JsonResponse({
                "ok": True,
                "tree": stale["tree"],
                "task_count": stale["task_count"],
                "stale": True,
                "message": f"Дерево из кэша (DL недоступен: {exc})",
            })
        hint = ""
        exc_text = str(exc)
        if "запрещён" in exc_text or "запрещен" in exc_text or "permission" in exc_text.lower():
            hint = (" · Зайдите на dl.gsu.by в курс (откройте любую его задачу), "
                    "чтобы DL-сессия активировала курс, и повторите загрузку. "
                    "После одной успешной загрузки дерево сохраняется и "
                    "становится доступно всем.")
        return JsonResponse(
            {"ok": False, "message": f"Ошибка DL API: {exc}{hint}"}, status=400
        )
    except Exception as exc:
        return JsonResponse({"ok": False, "message": f"Ошибка: {exc}"}, status=500)


def _parse_task_status_payload(request, *, max_nodes):
    """Разобрать course_id / language_id / node_ids из JSON или form-body.

    Возвращает ``(payload, error)``: payload — dict с валидными значениями,
    error — готовый JsonResponse(400) или None. Общий парсер для обоих
    эндпоинтов статусов задач (DRY).
    """
    try:
        if request.content_type == "application/json":
            raw = json.loads(request.body or "{}")
        else:
            raw = request.POST
        if not isinstance(raw, dict) and not hasattr(raw, "get"):
            raise TypeError("payload must be an object")
        course_id = int(raw.get("course_id"))
        language_id = int(raw.get("language_id"))
        raw_nodes = raw.get("node_ids")
        if isinstance(raw_nodes, str):
            node_ids = [int(x) for x in raw_nodes.split(",") if str(x).strip()]
        else:
            node_ids = [int(x) for x in (raw_nodes or [])]
    except (TypeError, ValueError, json.JSONDecodeError):
        return None, JsonResponse(
            {"ok": False, "message": "Некорректные course_id, language_id или node_ids"},
            status=400,
        )

    if course_id <= 0 or language_id <= 0:
        return None, JsonResponse(
            {"ok": False, "message": "course_id и language_id должны быть положительными"},
            status=400,
        )

    unique_nodes = []
    seen = set()
    for node_id in node_ids:
        if node_id <= 0:
            return None, JsonResponse(
                {"ok": False, "message": "node_ids должны быть положительными"},
                status=400,
            )
        if node_id not in seen:
            seen.add(node_id)
            unique_nodes.append(node_id)

    if not unique_nodes:
        return None, JsonResponse(
            {"ok": False, "message": "node_ids пуст"}, status=400,
        )
    if len(unique_nodes) > max_nodes:
        return None, JsonResponse(
            {"ok": False, "message": f"Слишком много node_ids (максимум {max_nodes})"},
            status=400,
        )
    return {
        "course_id": course_id,
        "language_id": language_id,
        "node_ids": unique_nodes,
    }, None


def admin_arm_solve_task_statuses_view(request):
    """Флаги решённости задач по языку — только из локальной БД.

    Дерево вызывает этот эндпоинт при загрузке и смене языка: в DL не ходим,
    поэтому смена языка перекрашивает уже открытое дерево мгновенно.
    """
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if not can_access_arm(request):
        return JsonResponse({"ok": False, "message": "Доступ запрещён."}, status=403)

    payload, error = _parse_task_status_payload(request, max_nodes=2000)
    if error is not None:
        return error

    statuses = statuses_for_nodes(
        course_id=payload["course_id"],
        programming_language_id=payload["language_id"],
        node_ids=payload["node_ids"],
    )
    return JsonResponse({
        "ok": True,
        "statuses": {str(node_id): status for node_id, status in statuses.items()},
        "refreshed_at": latest_refreshed_at(
            course_id=payload["course_id"],
            programming_language_id=payload["language_id"],
            node_ids=payload["node_ids"],
        ),
    })


def admin_arm_solve_refresh_task_statuses_view(request):
    """Прогон обновления флагов по DL ``POST /restapi/get-solutions``.

    Агрегирует все посылки, доступные DLSID-сессии (у админа DL — всех
    пользователей курса). Клиент присылает пачки узлов, чтобы показывать
    прогресс и не держать один долгий запрос.
    """
    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])
    if not can_access_arm(request):
        return JsonResponse({"ok": False, "message": "Доступ запрещён."}, status=403)

    payload, error = _parse_task_status_payload(
        request, max_nodes=REFRESH_MAX_NODES,
    )
    if error is not None:
        return error

    session_id = _resolve_session_id(request)
    if not session_id:
        return JsonResponse(
            {"ok": False, "message": "Нет DLSID — требуется авторизация на dl.gsu.by."},
            status=400,
        )

    started = time.monotonic()
    try:
        result = refresh_statuses(
            session_id=session_id,
            course_id=payload["course_id"],
            programming_language_id=payload["language_id"],
            node_ids=payload["node_ids"],
        )
    except ValueError as exc:
        return JsonResponse({"ok": False, "message": str(exc)}, status=400)
    except TaskStatusRefreshError as exc:
        # 502 — ошибка внешнего DL, а не запроса клиента.
        return JsonResponse({"ok": False, "message": str(exc)}, status=502)
    except Exception as exc:  # noqa: BLE001 — AJAX не должен получать HTML 500
        # Незапланированный сбой страницы ошибок Django отдал бы HTML, и клиент
        # показал бы его как «сессия истекла». Отдаём честный JSON 500.
        logger.exception("ARM task status refresh failed")
        return JsonResponse(
            {"ok": False, "message": f"Ошибка обновления статусов: {exc}"},
            status=500,
        )

    # Время ответа видно в логах: внешний nginx на dl.gsu.by держит дефолтный
    # proxy_read_timeout 60 с и на более долгий запрос отдаёт HTML 504 — по логу
    # видно, приближаемся ли мы к этому потолку.
    elapsed = time.monotonic() - started
    log = logger.warning if elapsed >= 30 else logger.info
    log(
        "ARM task status refresh: course=%s lang=%s nodes=%s %.1fs errors=%s",
        payload["course_id"], payload["language_id"], len(payload["node_ids"]),
        elapsed, len(result["errors"]),
    )

    return JsonResponse({
        "ok": True,
        "statuses": {
            str(node_id): status
            for node_id, status in result["statuses"].items()
        },
        "summary": result["summary"],
        "errors": result["errors"],
        "extension": result["extension"],
        "refreshed_at": result["refreshed_at"],
    })


def admin_arm_solve_start_view(request):
    """Старт «Пакетного решения» (run_type=batch)."""
    return _start_arm_run(request, run_type="batch")


def admin_arm_prompt_debug_start_view(request):
    """Старт «Отладки промтов» (run_type=prompt_debug)."""
    return _start_arm_run(request, run_type="prompt_debug")


def _parse_prompt_attempts(raw):
    """«Попыток на пару» из формы: пусто → дефолт; 0 = без ограничения.

    Вне 0..10 или не число → None (400). 0 — «долбить задачу, пока не решится
    или пока пользователь не нажмёт «Далее» на странице прогона».
    """
    if raw is None or str(raw).strip() == "":
        return PROMPT_DEBUG_DEFAULT_ATTEMPTS
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    if value < PROMPT_DEBUG_MIN_ATTEMPTS or value > PROMPT_DEBUG_MAX_ATTEMPTS:
        return None
    return value


def _start_arm_run(request, *, run_type):
    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")
    is_prompt_debug = run_type == PROMPT_DEBUG_RUN_TYPE

    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    import json as _json
    body = {}
    try:
        body = _json.loads(request.body or b"{}")
    except (ValueError, _json.JSONDecodeError):
        # Fall back to form data
        body = {
            "node_ids": request.POST.getlist("node_ids"),
            "models": request.POST.getlist("models"),
            "interface_language": request.POST.get("interface_language", "Русский"),
            "dl_test": request.POST.get("dl_test") == "1",
            "prompt_id": request.POST.get("prompt_id", "").strip() or None,
            "file_extension": request.POST.get("file_extension", "").strip(),
        }

    node_ids = body.get("node_ids") or request.POST.getlist("node_ids")
    model_keys = body.get("models") or request.POST.getlist("models")
    ui_language = body.get("interface_language", "Русский")
    dl_test = body.get("dl_test", False)
    if isinstance(dl_test, str):
        dl_test = dl_test == "1"
    # Язык программирования: основной путь — селектор на странице; расширение
    # выводится из языка автоматически (readonly, но принимаем и легаси-путь
    # с явным расширением).
    try:
        language_id = int(body.get("language_id") or request.POST.get("language_id") or 0)
    except (ValueError, TypeError):
        language_id = 0
    file_extension = (body.get("file_extension") or request.POST.get("file_extension") or "").strip()
    prog_lang_id, prog_lang_name, file_extension, lang_error = _resolve_solve_language(language_id, file_extension)
    if lang_error or not file_extension:
        return JsonResponse(
            {"ok": False, "message": lang_error or "Не выбрано расширение файла для тестирования."},
            status=400,
        )
    # Тема выбрана пользователем (для журнала прогона). Промпт — ручной
    # выбор из списка на странице (все промпты — студенческий контент, как в
    # chat-facing API); без ручного выбора промпт резолвится на КАЖДУЮ
    # задачу по её теме (ArmPromptBinding, mode=solve) в worker'е — тема
    # определяется из ветки DL, а не одна на весь прогон.
    topic_id = None
    topic_id_log = None
    topic_name_log = ""
    try:
        topic_id = int(body.get("arm_topic_id") or request.POST.get("arm_topic_id") or 0) or None
    except (ValueError, TypeError):
        topic_id = None
    # prompt_id может прийти числом из JSON — приводим к строке до strip().
    raw_prompt_id = str(body.get("prompt_id") or request.POST.get("prompt_id") or "").strip()
    prompt_override = None
    if raw_prompt_id:
        try:
            prompt_override = Prompt.objects.filter(id=int(raw_prompt_id)).first()
        except (ValueError, TypeError):
            prompt_override = None
        if prompt_override is not None and prompt_override.mode != Prompt.MODE_SOLVE:
            return JsonResponse(
                {"ok": False, "message": "Выбранный промпт не относится к режиму «Реши задачу»"},
                status=400,
            )
    if prompt_override is not None:
        prompt_id = prompt_override.pk
        prompt_name = prompt_override.prompt_name_ru or ""
    else:
        # «По привязке»: без явного промпта worker сам подбирает привязку
        # на каждую задачу (по теме из ветки DL). prompt_id остаётся None.
        prompt_id = None
        prompt_name = ""
    # «Отладка промтов»: лимит попыток на пару (включая первую) и права на
    # правку ВЫБРАННОГО промпта. Промпты «по привязке» проверяются в раннере
    # per-task (привязка резолвится только там); при отсутствии прав пара
    # помечается skipped, а не портит чужой промпт.
    prompt_attempts = 0
    if is_prompt_debug:
        prompt_attempts = _parse_prompt_attempts(
            body.get("prompt_attempts", request.POST.get("prompt_attempts"))
        )
        if prompt_attempts is None:
            return JsonResponse(
                {
                    "ok": False,
                    "message": (
                        "«Попыток на пару» — целое число от "
                        f"{PROMPT_DEBUG_MIN_ATTEMPTS} (0 — без ограничения) до "
                        f"{PROMPT_DEBUG_MAX_ATTEMPTS}."
                    ),
                },
                status=400,
            )
        if prompt_override is not None and not can_edit_prompt(request.user, prompt_override):
            return JsonResponse(
                {
                    "ok": False,
                    "message": f"Нет прав на редактирование промпта «{prompt_name}»",
                },
                status=400,
            )
    # Название прогона — необязательно, задаётся только при запуске
    # (хранится в AIModelTestRun.run_name).
    run_name = str(body.get("run_name") or request.POST.get("run_name") or "").strip()[:200]
    topic_name_log = (
        Topic.objects.filter(id=topic_id).values_list("topic_name_ru", flat=True).first() or ""
    ) if topic_id else ""
    # Статистика моделей (AIModelStats): чекбокс виден только суперюзерам,
    # и флаг принимаем только от суперюзера — клиенту не доверяем.
    record_stats = is_superuser_user(request.user) and bool(
        body.get("record_stats")
        or request.POST.get("record_stats") in ("1", "true", "True", "on")
    )
    # «Решённые задачи»: чекбокс оператора — сохранять в кэш (TaskSolution)
    # решения пар, прошедших DL-тест. Уже решённые (на этом языке) не трогаются.
    save_solutions = bool(
        body.get("save_solutions")
        or request.POST.get("save_solutions") in ("1", "true", "True", "on")
    )
    # Учитывать ли решённые задачи/опыт прогона в промпте пары. В форме
    # скрытый input value="0" + чекбокс value="1": снятый чекбокс → ["0"],
    # отмеченный → ["0","1"]. Старый клиент без поля → True (прежнее поведение).
    if "use_solution_examples" in body:
        raw_examples = body.get("use_solution_examples")
        use_solution_examples = (
            raw_examples in ("1", "true", "True", "on")
            if isinstance(raw_examples, str) else bool(raw_examples)
        )
    else:
        example_values = request.POST.getlist("use_solution_examples")
        use_solution_examples = ("1" in example_values) if example_values else True
    if is_prompt_debug:
        # Отладка промтов: промежуточный код (по ещё не сохранённому промпту)
        # в кэш «Решённых задач» не пишется, статистика моделей несопоставима
        # (пары решались разными версиями промпта) — все три флага off.
        record_stats = False
        save_solutions = False
        use_solution_examples = False
    # Course ID: берём из активного курса пользователя (не из запроса).
    # Фронтенд больше не отправляет course_id — он определяется автоматически.
    course_id_from_body = body.get("course_id") or request.POST.get("course_id")
    try:
        course_id = int(course_id_from_body) if course_id_from_body else None
    except (ValueError, TypeError):
        course_id = None
    if not course_id:
        # Определяем активный курс автоматически.
        course_id, course_err = _resolve_active_course_id(request)
        if course_err:
            return JsonResponse({"ok": False, "message": course_err}, status=400)

    # Тестирующая машина (Дельта) — по выбору оператора. Контракт DL (v1.4.2,
    # SendSolutionRequest.delta): машина передаётся как ID ("5") или ТОЧНОЕ
    # название ("DelTA4 at NIT1 Win10 x64"). Пусто — машину назначает DL.
    # Значение сверяем со списком машин (fetch_deltas): произвольная строка
    # ушла бы в DL и отбивалась бы 400 без внятного объяснения.
    delta = str(body.get("delta") or request.POST.get("delta") or "").strip()
    if delta:
        known = _fetch_delta_options()
        if known:
            known_ids = {str(d["id"]) for d in known}
            known_names = {d["name"] for d in known if d.get("name")}
            known_display = {d["display_name"] for d in known if d.get("display_name")}
            if delta not in known_ids and delta not in known_names and delta not in known_display:
                return JsonResponse(
                    {"ok": False, "message": "Выбранная тестирующая машина неизвестна DL."},
                    status=400,
                )

    session_id = _resolve_session_id(request)
    if not session_id:
        return JsonResponse(
            {"ok": False, "message": "Нет DLSID — требуется авторизация на dl.gsu.by."},
            status=400,
        )

    # Normalize node_ids to ints.
    node_id_ints = []
    for raw in node_ids:
        try:
            node_id_ints.append(int(raw))
        except (ValueError, TypeError):
            continue

    if not node_id_ints:
        return JsonResponse(
            {"ok": False, "message": "Не выбрано ни одной задачи из дерева DL."},
            status=400,
        )

    run_id, start_error = start_batch_solve_run(
        node_id_ints,
        model_keys,
        request.user.id,
        session_id,
        ui_language=ui_language,
        dl_test=dl_test,
        prompt_id=prompt_id,
        course_id=course_id,
        solve_file_extension=file_extension,
        solve_prog_lang_name=prog_lang_name,
        programming_language_id=prog_lang_id,
        programming_language_name=prog_lang_name,
        prompt_name=prompt_name,
        topic_id=topic_id,
        topic_name=topic_name_log,
        record_stats=record_stats,
        run_name=run_name,
        save_solutions=save_solutions,
        delta=delta,
        run_type=run_type,
        prompt_attempts=prompt_attempts,
        use_solution_examples=use_solution_examples,
    )
    if not run_id:
        return JsonResponse(
            {"ok": False, "message": start_error or "Не удалось запустить batch solve"},
            status=400,
        )

    return JsonResponse({"ok": True, "run_id": run_id, "run": get_arm_run_snapshot(run_id, light_results=True)})


def admin_arm_solve_status_view(request):
    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")

    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    run_id = (request.GET.get("run_id") or "").strip()
    if not run_id:
        return JsonResponse({"ok": False, "message": "run_id is required"}, status=400)

    # Поллинг каждые 2с: лёгкие результаты (lazy_body) — без поллинга десятков
    # МБ текста; тело результата грузится отдельно при раскрытии строки.
    run_snapshot = get_arm_run_snapshot(run_id, light_results=True)
    if not run_snapshot:
        return JsonResponse(
            {"ok": False, "message": "Процесс не найден или уже завершен"},
            status=404,
        )

    return JsonResponse({"ok": True, "run": run_snapshot})


def _run_id_from_request(request):
    """run_id из тела POST (JSON или form) — общий хвост cancel/pause/resume/rerun."""
    import json as _json
    body = {}
    try:
        body = _json.loads(request.body or b"{}")
    except (ValueError, _json.JSONDecodeError):
        body = {}
    return (body.get("run_id") or request.POST.get("run_id", "")).strip()


def admin_arm_solve_cancel_view(request):
    """Cancel a running batch-solve ARM job."""
    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")

    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    run_id = _run_id_from_request(request)
    if not run_id:
        return JsonResponse({"ok": False, "message": "run_id is required"}, status=400)

    found = cancel_arm_run(run_id)
    if not found:
        return JsonResponse(
            {"ok": False, "message": "Процесс не найден или уже завершен"},
            status=404,
        )

    return JsonResponse({"ok": True, "message": "Прерывание запрошено"})


def admin_arm_solve_pause_view(request):
    """Приостановка batch-прогона на границе пар (текущая пара доживает)."""
    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")

    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    run_id = _run_id_from_request(request)
    if not run_id:
        return JsonResponse({"ok": False, "message": "run_id is required"}, status=400)

    if not pause_arm_run(run_id):
        return JsonResponse(
            {"ok": False, "message": "Процесс не найден или уже завершен"},
            status=404,
        )

    return JsonResponse({
        "ok": True,
        "message": "Прогон приостановлен (текущая пара завершится)",
        "run": get_arm_run_snapshot(run_id, light_results=True),
    })


def admin_arm_solve_resume_view(request):
    """Снятие паузы: воркер продолжит с следующей пары."""
    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")

    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    run_id = _run_id_from_request(request)
    if not run_id:
        return JsonResponse({"ok": False, "message": "run_id is required"}, status=400)

    if not resume_arm_run(run_id):
        return JsonResponse(
            {"ok": False, "message": "Процесс не найден или уже завершен"},
            status=404,
        )

    return JsonResponse({
        "ok": True,
        "message": "Прогон продолжается",
        "run": get_arm_run_snapshot(run_id, light_results=True),
    })


def admin_arm_prompt_debug_skip_view(request):
    """Кнопка «Далее»: пропустить текущие пары зацикленной задачи.

    Пара закрывается на границе попыток (in-flight вызов модели доживает);
    правки не сохраняются — пара не решена. Работает только для прогонов
    «Отладки промтов».
    """
    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")

    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    run_id = _run_id_from_request(request)
    if not run_id:
        return JsonResponse({"ok": False, "message": "run_id is required"}, status=400)

    marked = request_prompt_debug_skip(run_id)
    if not marked:
        return JsonResponse(
            {
                "ok": False,
                "message": "Сейчас нет решаемой пары — пропускать нечего.",
            },
            status=404,
        )

    return JsonResponse({
        "ok": True,
        "message": f"Пропускаем {marked} пар(у/ы) — переход к следующей задаче",
        "run": get_arm_run_snapshot(run_id, light_results=True),
    })


def admin_arm_solve_rerun_pairs_view(request):
    """Перезапуск нерешённых пар (задача × модель) со слиянием в тот же прогон.

    Пары берутся из БД прогона (verdict != solved); клиент передаёт только
    run_id. Результаты вливаются в тот же run, отчёт пересобирается из всех
    строк. Возвращает обновлённый снапшот — страница продолжает поллить тот
    же run_id.
    """
    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")

    if request.method != "POST":
        return HttpResponseNotAllowed(["POST"])

    run_id = _run_id_from_request(request)
    if not run_id:
        return JsonResponse({"ok": False, "message": "run_id is required"}, status=400)

    session_id = _resolve_session_id(request)
    run_id_rerun, error, dropped_models = start_batch_rerun_pairs(run_id, request.user.id, session_id)
    if not run_id_rerun:
        return JsonResponse({"ok": False, "message": error or "Не удалось запустить перезапуск"}, status=400)

    message = "Перезапуск нерешённых пар запущен"
    if dropped_models:
        message += f" (модели недоступны, пропущены: {', '.join(dropped_models)})"
    return JsonResponse({
        "ok": True,
        "message": message,
        "run_id": run_id_rerun,
        "run": get_arm_run_snapshot(run_id_rerun, light_results=True),
    })


def admin_arm_solve_result_download_view(request, result_id):
    """Скачать извлечённый код модели как файл программы.

    Отдаёт ``AIModelTestResult.code`` как ``text/plain`` во вложении. Имя файла —
    ``<модель>_<task_id><file_extension>`` (``task_id`` — ID задачи DL из
    get-task-info, как и в имени файла, отправленном в DL; расширение из
    снимка, с ведущей точкой): у одной задачи скачивают решения нескольких
    моделей, пара «модель + задача» делает имя однозначным. Если taskId не
    подтянут (старая запись Task) — fallback на node_id узла (DL REST API,
    docs/dl-rest-api.json). У DL API поле имени файла при отправке решения
    отсутствует — подписываем единственное, что у нас под контролем, то есть
    скачивание. Файлы на диске не хранятся — содержимое берётся прямо из БД.
    """
    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")

    result = get_object_or_404(AIModelTestResult, pk=result_id)
    code = result.code or ""
    ext = (result.file_extension_snapshot or "").strip()
    if ext and not ext.startswith("."):
        ext = f".{ext}"
    # Sanitize ext: допускаем только ведущую точку + буквы/цифры — иначе символы
    # вроде " \r\n могли бы инъецировать в Content-Disposition. filename
    # собирается из проверенных частей.
    ext = re.sub(r"[^\w.]", "", ext)
    if ext and not ext.startswith("."):
        ext = f".{ext}"
    # Модель в имя файла: пробелы/спецсимволы → «_» (title может содержать
    # точки — «K2.7» — их оставляем). Пустой title и key — fallback на id.
    model_name = (result.model_title or result.model_key or "").strip()
    model_name = re.sub(r"[^\w.]+", "_", model_name).strip("._")
    # Задача в имя: task_id (ID задачи DL из get-task-info — тот же, что в
    # имени файла, отправленного в DL); у старых Task task_id может быть пуст —
    # тогда node_id узла. В легаси-одиночных прогонах task NULL — «_result_<id>».
    task_ref = ""
    if result.task:
        task_ref = str(result.task.task_id or result.task.node_id or "").strip()
    task_ref = re.sub(r"[^\w.]+", "_", task_ref).strip("._")
    if not model_name:
        base = f"result_{result_id}"
    elif not task_ref:
        base = f"{model_name}_result_{result_id}"
    else:
        base = f"{model_name}_{task_ref}"
    filename = f"{base}{ext}"

    response = HttpResponse(code, content_type="text/plain; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{filename}"'
    return response


def admin_arm_solve_result_body_view(request, result_id):
    """Тело одного batch-результата (lazy-загрузка для /arm/solve/).

    Страница «Пакетное решение» и поллинг статуса получают только метаданные
    результатов (light-снапшот с lazy_body=True) — иначе большой прогон
    раздувал HTML/JSON до десятков МБ. Тяжёлое тело (полный ответ, извлечённый
    код, DL-комментарии) подтягивается здесь при первом раскрытии строки.

    Чанковая загрузка большого raw_response (обрезанные пары — десятки КБ
    текста): GET-параметры ``offset`` (старт окна, по умолчанию 0) и
    ``length`` (длина окна в символах; 0/отсутствие — весь ответ целиком,
    обратная совместимость). При заданном ``length`` raw_response — срез +
    метаданные raw_total/raw_offset/raw_has_more/raw_next (первый чанк грузит
    UI, «Показать ещё» догружает остаток). Окно жёстко ограничено
    _BODY_RAW_CHUNK_MAX символами.
    Права — те же, что у всей ARM (can_access_arm), GET only.
    """
    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")

    if request.method != "GET":
        return HttpResponseNotAllowed(["GET"])

    result = get_object_or_404(AIModelTestResult, pk=result_id)

    def _int_param(name, default):
        try:
            return int(request.GET.get(name, "").strip() or default)
        except (TypeError, ValueError):
            return default

    raw = result.raw_response or ""
    offset = max(0, _int_param("offset", 0))
    length = _int_param("length", 0)

    test_data = parse_dl_test_data(result.dl_test_data)
    if not test_data and result.dl_queue_id and (result.verdict or "") != "solved":
        # Данных проваленного теста в строке нет (прогон сделан до появления
        # фичи) — пробуем забрать их из DL ПРЯМО СЕЙЧАС (DL ещё помнит
        # решение в очереди) и кешируем в строке, чтобы второй раз не ходить.
        session_id = _resolve_session_id(request)
        if session_id:
            try:
                fetched = fetch_failed_test_data(
                    session_id, result.dl_queue_id, result.dl_comment or "",
                )
            except Exception:  # noqa: BLE001 — данные теста не обязательны
                logger.exception("не удалось забрать данные проваленных тестов")
                fetched = []
            if fetched:
                test_data = fetched
                AIModelTestResult.objects.filter(pk=result.pk).update(
                    dl_test_data=json.dumps(fetched, ensure_ascii=False),
                )

    body = {
        "result_id": result.pk,
        "short_response": result.short_response or "",
        "code": result.code or "",
        "dl_comment": result.dl_comment or "",
        "dl_error": result.dl_error or "",
        # Имя файла решения, отправленного в DL («<модель>_<задача>.<ext>»).
        "dl_file_name": result.dl_file_name or "",
        # Входные данные и эталонные ответы проваленных тестов — по записи на
        # каждый подтверждённый провал (есть только у НЕ решённых пар, которым
        # DL разрешил выдачу теста).
        "dl_test_data": test_data,
        # Номер проваленного теста (из вердикта DL) — показываем в карточке.
        "dl_test_number": dl_failed_test_number_from_comment(result.dl_comment or ""),
        # Машина (Дельта), на которой DL проверял решение.
        "delta_id": result.delta_id or 0,
        "delta_name": result.delta_name or "",
        "truncated": bool(result.truncated),
        # «Отладка промтов»: попытки, дополнения и проверка пары (у обычных
        # batch-строк — пустой dict).
        "prompt_debug": result.prompt_debug or {},
        "raw_total": len(raw),
    }
    if length > 0:
        length = min(length, _BODY_RAW_CHUNK_MAX)
        window = raw[offset:offset + length]
        has_more = offset + len(window) < len(raw)
        body.update({
            "raw_response": window,
            "raw_offset": offset,
            "raw_has_more": has_more,
            "raw_next": offset + len(window) if has_more else None,
        })
    else:
        body["raw_response"] = raw
        body["raw_has_more"] = False
    return JsonResponse({"ok": True, "result": body})


def admin_arm_solve_report_xlsx_view(request, run_id):
    """XLSX-отчёт batch-прогона (матрица задача×модель) по run_id.

    Серверная генерация с автошириной колонок (см. export.build_arm_results_xlsx)
    — раньше матрицу собирал и клиентский CSV в _ai_batch_results.html. Работает
    и для живого in-memory прогона, и для завершённого (DB-fallback внутри
    get_arm_run_snapshot).
    """
    from .request_logs import _arm_results_xlsx_response

    if not can_access_arm(request):
        return HttpResponseForbidden("Access denied")

    run_id = (run_id or "").strip()
    if not run_id:
        return JsonResponse({"ok": False, "message": "run_id is required"}, status=400)

    run_snapshot = get_arm_run_snapshot(run_id)
    if not run_snapshot:
        return JsonResponse(
            {"ok": False, "message": "Процесс не найден или уже завершен"},
            status=404,
        )
    results = run_snapshot.get("results") or []
    if not results:
        return JsonResponse({"ok": False, "message": "В прогоне нет результатов"}, status=404)

    # Прогон ещё идёт — файл содержит только завершённые к этому моменту
    # пары; помечаем это прямо в шапке листа «Сводка», чтобы цифры в Excel
    # не читались как «работа почти закончена» (см. живую «Сводку» в UI).
    note = None
    if run_snapshot.get("status") in ("running", "paused"):
        total = run_snapshot.get("total_pairs") or 0
        completed = run_snapshot.get("completed_pairs") or 0
        note = (
            f"ВНИМАНИЕ: работа ещё выполняется — в файле завершённые пары на момент скачивания"
            f" ({completed} из {total})."
        )

    return _arm_results_xlsx_response(results, run_id, note=note)
