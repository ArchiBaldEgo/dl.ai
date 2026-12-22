"""Доска задач «Таски» (ТЗ 2026-10-19, правки 2026-10-20; архив 2026-10-20).

Два типа тасков-вкладок: «Фронт работы» (front) и «Хотелки» (wish) — у
каждого СВОЙ числовой уникальный номер с №1 (меньше = важнее, выдаётся
сервером: НОВЫЙ таск встаёт первым (№1), существующие сдвигаются на +1;
порядок меняют перетаскиванием строк → tasks/reorder/ перенумеровывает
1..N в пределах присланного вида).
Псевдо-вкладки-фильтры: «Не взятые» (unclaimed) — весь свободный фронт,
«Поиск» (search) — ВСЕ активные таски (фронт первым) с фильтром «Кто взял»,
«Мои таски» (mine) — взятые пользователем, «Закрытые» (closed) — архив
выполненных. Поручать таск (кнопка «Поручено» на доске) может ТОЛЬКО суперюзер —
ЛЮБОМУ активному пользователю (поиск по ФИО/ID: tasks/users/search/). Если
человек не в группе «Разработчик», он зачисляется туда автоматически
(маркер AIDevTaskDeveloperGrant — ai/services/task_developers.py), а после
закрытия его последнего активного таска авто-роль снимается; ручное членство
из «Групп доступа» не трогается. Назначение перезаписывает
taken_by/taken_at (перепоручение разрешено). Закрыть таск может
суперюзер/action.task_close ЛИБО назначенный разработчик (taken_by).
Закрытие НЕ удаляет таск: closed_at/closed_by ставятся,
priority_no сбрасывается (номерное пространство свободно), взятый
(closed) таск пропадает из всех рабочих видов и попадает в «Закрытые»
(разграничение по датам закрытия, типу и исполнителю + «кто дал»/«кто
выполнил»/«когда»), откуда суперюзер/action.task_close может ВЕРНУТЬ его
на доску (tasks/reopen/: closed-поля в NULL, новый номер max+1 внутри вида;
исполнитель (taken_by) СОХРАНЯЕТСЯ — таск сразу возвращается тому, кто его
взял). Создать/закрыть/вернуть —
суперюзер либо ключи
action.task_create/task_close (см. «Группы доступа»); переставить —
superuser/action.task_reorder. Взять может любой, кто допущен в админку
(page.tasks — baseline, ТЗ 2026-10-19): taken_by/taken_at пишутся атомарно
(условный UPDATE — «первый успел»). ModelAdmin не регистрируется —
страница целиком кастомная, по тому же образцу, что «Закреплённые
пакетные решения» (pinned.py).
"""

import json
import re
import logging
from datetime import date, datetime, timedelta

from django.contrib.auth import get_user_model
from django.contrib import messages
from django.db import IntegrityError, transaction
from django.db.models import F, Max, Q
from django.http import HttpResponseForbidden, JsonResponse
from django.template.response import TemplateResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST
from django.shortcuts import redirect

from ai.core.constants import BUILTIN_GROUP_DEVELOPER, MOSCOW_TZ
from ..models import AIDevTask, AIAccessGroup, ExternalDLAccount, DevTaskDirection
from ..services.education_backfill import schedule_education_backfill
from ..services.education_directory import education_title_maps, group_display
from ..services.task_developers import (
    ensure_task_developer,
    release_task_developer_if_idle,
)
from ..services.user_directory import search_users_for_sharing

from .permissions import (
    can_access_tasks,
    is_prompt_developer_user,
    is_staff_or_superuser,
    is_superuser_user,
    user_has_key,
)
from .site import ai_admin_site


TASKS_URL = "/ai/admin/tasks/"

logger = logging.getLogger(__name__)


def _claimant_display(user, edu_maps=None):
    """``"ФИО (группа)"`` взявшего таск разработчика.

    ФИО — общее имя админской шапки (``_user_display_name``, DRY), группа —
    DL-учебная из справочника (education_group_mask_id → DLEducationName,
    рендер-резидент: правка справочника чинит строки задним числом);
    без DL-аккаунта/справочника — ролевая метка («Разработчик промптов» и
    т.п.). Формат совпадает с «Обновлениями» (AuthorAlias.display_label).
    """
    if user is None:
        return ""
    name = ai_admin_site._user_display_name(user)
    if edu_maps is None:
        edu_maps = education_title_maps()
    _, groups, _schools_school = edu_maps
    try:  # reverse OneToOne на отсутствующую запись кидает DoesNotExist
        account = user.external_dl_account
    except ExternalDLAccount.DoesNotExist:
        account = None
    group = group_display(groups, account)
    if group == "—":
        group = ai_admin_site._user_role_label(
            user,
            is_superuser_user(user),
            is_staff_or_superuser(user),
            is_prompt_developer_user(user),
        )
    return f"{name} ({group})"


def _forbid(message="Access denied", status=403):
    return JsonResponse({"ok": False, "message": message}, status=status)


def _parse_date_param(value):
    """GET-дату «YYYY-MM-DD» (инпут type=date) → date; мусор/пусто → None
    (фильтр молча не применяется, как мусорный ?taken= на «Поиске»)."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _msk_day_start(day):
    """Полночь дня в Московском часовом поясе (aware) — граница фильтра по
    closed_at. UTC-полночь (TIME_ZONE=UTC) резала бы вечерние закрытия в
    соседний день относительно показанных в {% timezone moscow_tz %} дат."""
    return timezone.make_aware(
        datetime.combine(day, datetime.min.time()), MOSCOW_TZ
    )


def admin_tasks_view(request):
    """Страница «Таски»: вкладки, таблица, форма создания.

    Вкладки — серверные (?kind=), URL шарится. Реальные виды — front/wish
    (у обоих свои номера с №1); ПСЕВДО-вкладки-фильтры: unclaimed («Не
    взятые» — весь свободный фронт), search («Поиск» — все активные таски,
    фронт первым, фильтр ?taken=<user_id> по взявшему), mine («Мои таски» —
    взятые пользователем), closed («Закрытые» — архив: разграничение по
    датам закрытия ?closed_from/?closed_to (вкл., МСК), типу ?task_kind= и
    исполнителю ?done_by=<user_id>, «кто дал»/«кто
    выполнил»/«когда закрыт», возврат на доску).
    Перетаскивание включается draggable + data-reorder="1" только у тех,
    кому можно (право), и только на вкладках реальных видов (front/wish).
    """
    if not can_access_tasks(request):
        return HttpResponseForbidden("Access denied")
    superuser = is_superuser_user(request.user)
    active_taken = ""  # выбранный «Кто взял» на «Поиске» (id строкой)
    closed_from = None  # границы фильтра «Закрыт …—…» на вкладке «Закрытые»
    closed_to = None
    closed_kind = ""  # выбранный тип («Фронт работы»/«Хотелки») в архиве
    closed_done_by = ""  # выбранный «Кто выполнил» в архиве (id строкой)

    VIEW_MINE = "mine"
    VIEW_UNCLAIMED = "unclaimed"
    VIEW_SEARCH = "search"
    VIEW_CLOSED = "closed"
    kind = request.GET.get("kind") or AIDevTask.Kind.FRONT
    if kind not in dict(AIDevTask.Kind.choices) and kind not in (
        VIEW_MINE, VIEW_UNCLAIMED, VIEW_SEARCH, VIEW_CLOSED
    ):
        kind = AIDevTask.Kind.FRONT

    rows_qs = AIDevTask.objects.select_related(
        "taken_by", "taken_by__external_dl_account",
        "closed_by", "closed_by__external_dl_account",
        "created_by", "created_by__external_dl_account",
    )
    is_closed_tab = kind == VIEW_CLOSED
    # Рабочие виды показывают ТОЛЬКО незакрытое (closed_at IS NULL), архив —
    # только закрытое: isnull = not is_closed_tab.
    rows_qs = rows_qs.filter(
        closed_at__isnull=not is_closed_tab
    )
    if kind == VIEW_MINE:
        # Псевдо-вкладка «Мои таски»: ТОЛЬКО взятые пользователем. NULL-номера
        # легаси ВСЕГДА в конец: nulls_last явно, иначе sqlite (NULLs first)
        # и Postgres (NULLs last) расходятся.
        rows_qs = rows_qs.filter(
            taken_by=request.user
        ).order_by(F("priority_no").asc(nulls_last=True), "-created_at", "-id")
    elif kind == VIEW_UNCLAIMED:
        # По ТЗ: «Не взятые» — весь ВОЛЬНЫЙ фронт; взять можно прямо отсюда.
        rows_qs = rows_qs.filter(
            kind=AIDevTask.Kind.FRONT, taken_by__isnull=True
        ).order_by("priority_no", "-created_at", "-id")
    elif kind == VIEW_SEARCH:
        # «Поиск»: ВСЕ активные таски, фронт первым («front» < «wish»
        # строково). NULL-номера легаси — в конец (nulls_last, см. выше).
        rows_qs = rows_qs.order_by(
            "kind", F("priority_no").asc(nulls_last=True), "-created_at", "-id"
        )
        taker_param = (request.GET.get("taken") or "").strip()
        if taker_param:
            try:
                rows_qs = rows_qs.filter(taken_by_id=int(taker_param))
            except ValueError:
                pass  # мусорное значение — просто показываем все
        active_taken = taker_param if taker_param.isdigit() else ""
    elif kind == VIEW_CLOSED:
        # Архив «Закрытые»: свежие закрытия первыми; диапазон дат закрытия —
        # обе границы включительно («по» = до конца дня, МСК); тип и
        # исполнитель — как «Кто взял» на «Поиске» (мусорное значение —
        # фильтр молча не применяется).
        rows_qs = rows_qs.order_by("-closed_at", "-id")
        closed_from = _parse_date_param(request.GET.get("closed_from"))
        closed_to = _parse_date_param(request.GET.get("closed_to"))
        if closed_from:
            rows_qs = rows_qs.filter(closed_at__gte=_msk_day_start(closed_from))
        if closed_to:
            rows_qs = rows_qs.filter(
                closed_at__lt=_msk_day_start(closed_to) + timedelta(days=1)
            )
        closed_kind = (request.GET.get("task_kind") or "").strip()
        if closed_kind and closed_kind not in dict(AIDevTask.Kind.choices):
            closed_kind = ""
        if closed_kind:
            rows_qs = rows_qs.filter(kind=closed_kind)
        closed_done_by = (request.GET.get("done_by") or "").strip()
        if closed_done_by and closed_done_by.isdigit():
            rows_qs = rows_qs.filter(taken_by_id=int(closed_done_by))
        else:
            closed_done_by = ""
    else:
        rows_qs = rows_qs.filter(kind=kind).order_by(
            "priority_no", "-created_at", "-id"
        )

    edu_maps = education_title_maps()
    kind_labels = dict(AIDevTask.Kind.choices)
    rows = []
    # Пользователи, чьё ФИО/группа показываются на доске («кто дал»/«кто взял»
    # и варианты фильтров) — по ним дозагружаем название группы из DL.
    participant_ids = set()
    # Закрывать может суперюзер/action.task_close или НАЗНАЧЕННЫЙ исполнитель
    # (taken_by) — кнопка «Закрыть» показывается по строке, а не глобально.
    can_close_globally = (
        superuser or user_has_key(request.user, "action.task_close")
    )
    DIRECTION_LABELS = dict(DevTaskDirection.objects.values_list("code", "label"))
    for task in rows_qs:
        if task.created_by_id:
            participant_ids.add(task.created_by_id)
        if task.taken_by_id:
            participant_ids.add(task.taken_by_id)
        if task.closed_by_id:
            participant_ids.add(task.closed_by_id)
        rows.append({
            "id": task.pk,
            "kind": task.kind,
            # Метка типа нужна только на архивной вкладке (там нет колонок
            # видов), но строится одинаково для всех строк.
            "kind_label": kind_labels.get(task.kind, task.kind),
            "direction": task.direction,
            "direction_label": DIRECTION_LABELS.get(task.direction, ""),

            "priority_no": task.priority_no,
            "title": task.title,
            "description": task.description,
            "estimate": task.estimate,
            "creator": _claimant_display(task.created_by, edu_maps),
            "created_at": task.created_at,
            "taken": task.taken_by_id is not None,
            # «Кто выполнил»: исполнитель (в т.ч. НАЗНАЧЕННЫЙ суперюзером);
            # легаси-страховка — закрывший, если исполнителя нет.
            "claimant": _claimant_display(
                task.taken_by or task.closed_by, edu_maps
            ),
            "taken_at": task.taken_at,
            "closed_at": task.closed_at,
            "claim_url": f"{TASKS_URL}{task.pk}/claim/",
            "close_url": f"{TASKS_URL}{task.pk}/close/",
            "reopen_url": f"{TASKS_URL}{task.pk}/reopen/",
            "assign_url": f"{TASKS_URL}{task.pk}/assign/",
            # Назначенный разработчик закрывает СВОЙ таск; суперюзер —
            # любой (сюда же action.task_close).
            "can_close": (
                can_close_globally or task.taken_by_id == request.user.pk
            ),
            "closed_by_display": (
              _claimant_display(task.closed_by, edu_maps) if task.closed_by_id else ""
            ),
            # Правка — только автору (ТЗ владельца) и только на рабочих
            # видах (фронт/хотелки); в архиве кнопки правки нет.
            "can_edit": _can_edit_task(request, task) and task.closed_at is None,
            "edit_url": f"{TASKS_URL}{task.pk}/edit/",
        })

    can_reorder_kind = kind in (AIDevTask.Kind.FRONT, AIDevTask.Kind.WISH)
    can_reorder = (
        (superuser or user_has_key(request.user, "action.task_reorder"))
        and can_reorder_kind
    )
    def _taker_options(user_ids):
        """Селект-варианты «Кто взял/выполнил»: «ФИО (группа)» по списку pk
        (DRY для «Поиска» и архива; порядок — по username, у обоих фильтров)."""
        options = []
        for user in get_user_model().objects.filter(
            pk__in=set(uid for uid in user_ids if uid)
        ).order_by("username"):
            participant_ids.add(user.pk)
            options.append(
                {"id": user.pk, "name": _claimant_display(user, edu_maps)}
            )
        return options

    # «Поручено» — только суперюзер; исполнителя ищет AJAX-автокомплит по
    # ВСЕМ активным пользователям (tasks/users/search/), поэтому статический
    # список членов группы «Разработчик» на странице больше не нужен.
    can_assign = superuser

    # Фильтр «Кто взял» на «Поиске»: только те, кто хоть что-то взял.
    taken_options = []
    if kind == VIEW_SEARCH:
        taken_options = _taker_options(
            AIDevTask.objects.exclude(taken_by=None)
            .filter(closed_at__isnull=True)
            .values_list("taken_by_id", flat=True)
            .distinct()
        )
    # «Кто выполнил» в архиве: те, по чьим закрытым таскам есть исполнитель.
    closed_done_options = []
    if is_closed_tab:
        closed_done_options = _taker_options(
            AIDevTask.objects.exclude(taken_by=None)
            .filter(closed_at__isnull=False)
            .values_list("taken_by_id", flat=True)
            .distinct()
        )
    # Название группы в «ФИО (группа)» берётся из DL (education_group_name);
    # у тех, кто залогинился до появления EducationInfo в DL API, поля пустые —
    # дозагружаем их В ФОНЕ (страница не ждёт DL, группы появятся при следующем
    # открытии доски) — тот же приём, что в дневном отчёте.
    try:
        _accounts = ExternalDLAccount.objects.filter(
            user_id__in=participant_ids
        ).only(
            "external_user_id", "education_group_name", "education_school_name"
        )
        _missing = [
            acc.external_user_id for acc in _accounts
            if not (acc.education_group_name or "").strip()
            or not (acc.education_school_name or "").strip()
        ]
        if _missing:
            schedule_education_backfill(_missing)
    except Exception:  # noqa: BLE001 — дозагрузка не должна ломать доску
        logger.exception("education backfill scheduling failed")

    direction = request.GET.get("direction", "")
    if direction and not DevTaskDirection.objects.filter(code=direction, is_active=True).exists():
        direction = ""
    if direction:
        if hasattr(rows, "filter"):
            rows = rows.filter(direction=direction).order_by(
                "kind", F("priority_no").asc(nulls_last=True), "-created_at", "-id"
        )
        else:
            rows = [r for r in rows if r.get("direction") == direction]
    context = {
        **ai_admin_site.each_context(request),
        "title": "Таски",
        "directions": [(d.code, d.label) for d in DevTaskDirection.objects.filter(is_active=True).order_by("label")],
        "current_direction": direction,
        "rows": rows,
        "active_kind": kind,
        "tabs": [
            {"kind": value, "label": label, "url": f"{TASKS_URL}?kind={value}"}
            for value, label in AIDevTask.Kind.choices
        ] + [
            {"kind": VIEW_UNCLAIMED, "label": "Не взятые", "url": f"{TASKS_URL}?kind={VIEW_UNCLAIMED}"},
            {"kind": VIEW_SEARCH, "label": "Поиск", "url": f"{TASKS_URL}?kind={VIEW_SEARCH}"},
            {"kind": VIEW_MINE, "label": "Мои таски", "url": f"{TASKS_URL}?kind={VIEW_MINE}"},
            {"kind": VIEW_CLOSED, "label": "Закрытые", "url": f"{TASKS_URL}?kind={VIEW_CLOSED}"},
        ],
        "create_kinds": [
            {"kind": value, "label": label, "selected": value == (kind if kind in dict(AIDevTask.Kind.choices) else AIDevTask.Kind.FRONT)}
            for value, label in AIDevTask.Kind.choices
        ],
        "can_reorder": can_reorder,
        "taken_options": taken_options,
        "active_taken": active_taken,
        "closed_from": closed_from.isoformat() if closed_from else "",
        "closed_to": closed_to.isoformat() if closed_to else "",
        "closed_done_options": closed_done_options,
        "closed_done_by": closed_done_by,
        "closed_kind": closed_kind,
        "can_create": (
            (superuser or user_has_key(request.user, "action.task_create"))
        ),
        "can_close": can_close_globally,
        "can_assign": can_assign,
        "assign_search_url": f"{TASKS_URL}users/search/",
        "moscow_tz": MOSCOW_TZ,
    }
    return TemplateResponse(request, "admin/ai/tasks.html", context)


@require_POST
def admin_task_create_view(request):
    """Создание таска: суперюзер или action.task_create.

    Номер приоритета присваивает СЕРВЕР: новый таск встаёт ПЕРВЫМ (№1),
    существующие активные таски вида сдвигаются на +1 — свежий таск виден
    сверху доски, а не в конце. У фронта и хотелок нумерация раздельная
    (оба с №1, констрейнт по (kind, priority_no)).
    """
    if not request.user.is_authenticated:
        return _forbid()
    if not (is_superuser_user(request.user) or user_has_key(request.user, "action.task_create")):
        return _forbid("Создавать таски может только суперпользователь")
    title = (request.POST.get("title") or "").strip()
    if not title:
        return JsonResponse(
            {"ok": False, "message": "Название таска обязательно"}, status=400
        )
    kind = (request.POST.get("kind") or AIDevTask.Kind.FRONT).strip()
    if kind not in dict(AIDevTask.Kind.choices):
        return JsonResponse({"ok": False, "message": "Неизвестный тип таска"}, status=400)
    direction = (request.POST.get("direction") or "").strip()
    if direction and not DevTaskDirection.objects.filter(code=direction, is_active=True).exists():
        return JsonResponse(
            {"ok": False, "message": "Неизвестное направление работы"}, status=400
        )
    kwargs = {
        "title": title,
        "description": (request.POST.get("description") or "").strip(),
        "estimate": (request.POST.get("estimate") or "").strip(),
        "direction": direction,
        "kind": kind,
        "created_by": request.user,
    }
    try:
        with transaction.atomic():
            # Новый таск — первым: активные строки вида сдвигаются на 2..N.
            # Двухпроходная перенумерация (сначала NULL, потом номера) —
            # частичный уникальный констрейнт (kind, priority_no) запрещает
            # промежуточные коллизии при прямом сдвиге. select_for_update
            # сериализует одновременные создания (sqlite его игнорирует).
            active_ids = list(
                AIDevTask.objects.select_for_update()
                .filter(kind=kind, closed_at__isnull=True)
                .order_by(F("priority_no").asc(nulls_last=True), "-created_at", "-id")
                .values_list("pk", flat=True)
            )
            # Сбрасываем номера ТОЛЬКО у заблокированных строк: таск, который
            # успел вставить параллельный create, в наш снимок не попал —
            # его №1 трогать нельзя (иначе он молча стал бы NULL). Наш create
            # тогда упрётся в констрейнт и честно вернёт 409.
            AIDevTask.objects.filter(pk__in=active_ids).update(priority_no=None)
            for number, task_id in enumerate(active_ids, start=2):
                AIDevTask.objects.filter(pk=task_id).update(priority_no=number)
            kwargs["priority_no"] = 1
            task = AIDevTask.objects.create(**kwargs)
    except IntegrityError:
        # Гонка двух одновременных созданий (оба ставят новый таск №1) —
        # честный 409.
        return JsonResponse(
            {"ok": False, "message": "Доска менялась — повторите создание"},
            status=409,
        )


    return JsonResponse({"ok": True, "id": task.pk})


#: Виды тасков, в которых редактирование разрешено: «Фронт работы» и
#: «Хотелки». Архив «Закрытые» — не редактируется (таск уже отработан),
#: псевдо-вкладки-фильтры («Не взятые», «Поиск», «Мои таски») — показывают
#: те же строки фронта/хотелок, поэтому правка там доступна тоже.
EDITABLE_KINDS = (AIDevTask.Kind.FRONT, AIDevTask.Kind.WISH)


def _can_edit_task(request, task) -> bool:
    """Может ли текущий пользователь править ЭТОТ таск.

    По ТЗ владельца: редактировать может ТОЛЬКО тот, кто создал таск.
    Права на доску (page.tasks) — только вход; сама правка — по авторству.
    Superuser-override НЕТ: правило владельца буквальное («ТОЛЬКО тому,
    что создал»), иначе суперюзер правил бы чужие таски мимо воли авторов.
    """
    if not request.user.is_authenticated:
        return False
    if task is None or task.created_by_id != request.user.pk:
        return False
    # Вид таска должен быть редактируемым (фронт/хотелки). Архив — нет.
    return task.kind in EDITABLE_KINDS


@require_POST
def admin_task_edit_view(request, task_id):
    """Редактирование таска: название, описание, срок.

    Править может ТОЛЬКО автор таска (создатель) — по ТЗ владельца. Вид
    таска (фронт/хотелки) и его номер НЕ меняются: это ломало бы нумерацию
    вида (сквозная, с №1) и констрейнт (kind, priority_no).

    Тело — JSON ``{"title", "description", "estimate"}`` (тот же формат, что
    у create, только без kind). Пустое название — 400. Чужой таск — 403
    (не 404: существование чужого таска и так видно на доске).
    """
    if not request.user.is_authenticated:
        return _forbid()
    raw = request.body or b""
    if not raw.strip():
        payload = {}
    else:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return _forbid("Некорректный запрос", status=400)
    task = AIDevTask.objects.filter(pk=task_id).only(
        "pk", "kind", "created_by_id", "closed_at",
    ).first()
    if task is None:
        return JsonResponse({"ok": False, "message": "Таск не найден"}, status=404)
    if not _can_edit_task(request, task):
        return _forbid("Редактировать таск может только его автор")
    if task.closed_at is not None:
        return JsonResponse(
            {"ok": False, "message": "Закрытый таск не редактируется"}, status=409
        )
    title = (payload.get("title") or "").strip()
    if not title:
        return JsonResponse(
            {"ok": False, "message": "Название таска обязательно"}, status=400
        )
    task.title = title[:200]
    task.description = (payload.get("description") or "").strip()
    task.estimate = (payload.get("estimate") or "").strip()[:100]
    direction = (payload.get("direction") or "").strip()
    if direction and not DevTaskDirection.objects.filter(code=direction, is_active=True).exists():
        return JsonResponse(
            {"ok": False, "message": "Неизвестное направление работы"}, status=400
        )
    task.direction = direction
    task.save(update_fields=["title", "description", "estimate", "direction"])
    # Сохранённые значения — клиент обновляет карточку НА МЕСТЕ (без
    # перезагрузки страницы: перезагрузка выбрасывала оператора наверх).
    return JsonResponse({
        "ok": True,
        "title": task.title,
        "description": task.description,
        "estimate": task.estimate,
    })


@require_POST
def admin_task_reorder_view(request):
    """Перенумеровать таски одного вида по присланному порядку (drag&drop).

    Тело: JSON {"kind": "front"|"wish", "ids": [...]} — порядок тасков вида
    после дропа (kind опционален, дефолт front — назадсовместимо с прежним
    телом {"ids": [...]}). Права: суперюзер или action.task_reorder.
    Множество id должно ТОЧНО совпасть с текущим множеством pk этого вида
    БЕЗ закрытых (гонка create/close/reopen и вид-мисматч → 409, доска на
    сервере не трогается).
    В transaction.atomic() строки получают номера 1..N — заодно уплотняются
    дырки от закрытых тасков (select_for_update не нужен: sqlite-тесты его
    не знают, конфликт уникальности в атомарном блоке даёт IntegrityError →
    409; констрейнт по (kind, priority_no) — сброс номеров СВОЕГО вида не
    задевает номера другого).
    """
    if not request.user.is_authenticated:
        return _forbid()
    if not (is_superuser_user(request.user) or user_has_key(request.user, "action.task_reorder")):
        return _forbid("Порядок меняет только суперпользователь")
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _forbid("Некорректный запрос", status=400)
    if not isinstance(payload, dict):
        return _forbid("Некорректный запрос", status=400)
    ids = payload.get("ids")
    if not isinstance(ids, list) or not all(
        isinstance(value, int) for value in ids
    ):
        return _forbid("Некорректный порядок", status=400)
    kind = payload.get("kind") or AIDevTask.Kind.FRONT
    if kind not in dict(AIDevTask.Kind.choices):
        return JsonResponse({"ok": False, "message": "Неизвестный тип таска"}, status=400)

    current_order = list(
        AIDevTask.objects.filter(kind=kind, closed_at__isnull=True)
        .order_by("priority_no", "pk")
        .values_list("pk", flat=True)
    )
    if len(set(ids)) != len(ids) or not set(ids).issubset(current_order):
        return JsonResponse(
            {"ok": False, "message": "Доска изменилась — обновите страницу"},
            status=409,
        )
    visible = set(ids)
    slots = [pos for pos, task_id in enumerate(current_order) if task_id in visible]
    new_order = list(current_order)
    for slot, task_id in zip(slots, ids):
        new_order[slot] = task_id
    try:
        with transaction.atomic():
            AIDevTask.objects.filter(
                kind=kind, closed_at__isnull=True
            ).update(priority_no=None)
            for number, task_id in enumerate(new_order, start=1):
                AIDevTask.objects.filter(pk=task_id, kind=kind).update(
                    priority_no=number
                )
    except IntegrityError:
        return JsonResponse(
            {"ok": False, "message": "Доска изменилась — обновите страницу"},
            status=409,
        )
    return JsonResponse({"ok": True})


@require_POST
def admin_task_claim_view(request, task_id):
    """Взять таск: любой с доступом к доске.

    Атомарный условный UPDATE: строка обновляется только если таск ещё
    свободен И не закрыт (закрытое в архиве нельзя «перевзять») — второй
    конкурент получает 0 строк и 409 (sqlite-тесты
    не знают select_for_update(skip_locked=True), поэтому не он).
    """
    if not can_access_tasks(request):
        return _forbid()
    task = AIDevTask.objects.filter(pk=task_id).only(
        "pk", "closed_at"
    ).first()
    if task is None:
        return JsonResponse({"ok": False, "message": "Таск не найден"}, status=404)
    if task.closed_at is not None:
        return JsonResponse(
            {"ok": False, "message": "Таск закрыт — верните его на доску прежде чем взять"},
            status=409,
        )
    claimed = (
        AIDevTask.objects.filter(
            pk=task_id, taken_by__isnull=True, closed_at__isnull=True
        )
        .update(taken_by=request.user, taken_at=timezone.now())
    )
    if not claimed:
        return JsonResponse(
            {"ok": False, "message": "Таск уже взят"},
            status=409,
        )
    return JsonResponse({"ok": True})


@require_GET
def admin_task_user_search_view(request):
    """AJAX-поиск исполнителя для «Поручено» — только суперюзер.

    Ищет по ВСЕМ активным пользователям (не только по группе «Разработчик»):
    правила запроса — ``ai/services/user_search.py`` (ФИО в любом порядке,
    инициалы, точный id, форма ``id_12345``). Ответ —
    ``{ok, users: [{id, name, dl_id, is_developer}]}``; ``is_developer``
    говорит клиенту, будет ли человек добавлен в группу при назначении.
    """
    if not is_superuser_user(request.user):
        return _forbid("Искать исполнителя может только суперпользователь")
    users = search_users_for_sharing(request.GET.get("q"))
    # Один запрос на всю выдачу вместо N запросов «в группе ли он»:
    # developer_ids — множество pk участников встроенной «Разработчика».
    developer_ids = set(
        AIAccessGroup.objects.filter(name=BUILTIN_GROUP_DEVELOPER)
        .values_list("users__pk", flat=True)
    )
    developer_ids.discard(None)
    return JsonResponse({
        "ok": True,
        "users": [
            {
                "id": user["id"],
                "name": user["display"],
                "dl_id": user["dl_id"],
                "is_developer": user["id"] in developer_ids,
            }
            for user in users
        ],
    })


@require_POST
def admin_task_assign_view(request, task_id):
    """Поручать таск — ТОЛЬКО суперюзер, ЛЮБОМУ активному пользователю.

    Тело — JSON ``{"user_id": <pk>}``. Если человек не в группе
    «Разработчик», он зачисляется туда автоматически (маркер авто-роли —
    ``ensure_task_developer``), иначе исполнитель не увидел бы доску.
    Назначать можно и на уже взятого (перепоручение): taken_by/taken_at
    перезаписываются, closed-поля не трогаются. Закрытый таск не
    поручается — сначала «Вернуть» (409). ФИО назначенного сохраняется в
    taken_by и после закрытия: архив всегда показывает, кто выполнял.
    """
    if not request.user.is_authenticated:
        return _forbid()
    if not is_superuser_user(request.user):
        return _forbid("Поручать таски может только суперпользователь")
    try:
        payload = json.loads(request.body or b"{}")
    except json.JSONDecodeError:
        return _forbid("Некорректный запрос", status=400)
    if not isinstance(payload, dict):
        return _forbid("Некорректный запрос", status=400)
    user_id = payload.get("user_id")
    if not isinstance(user_id, int) or isinstance(user_id, bool):
        return JsonResponse(
            {"ok": False, "message": "Выберите разработчика"}, status=400
        )
    task = AIDevTask.objects.filter(pk=task_id).only(
        "pk", "closed_at"
    ).first()
    if task is None:
        return JsonResponse({"ok": False, "message": "Таск не найден"}, status=404)
    if task.closed_at is not None:
        return JsonResponse(
            {"ok": False, "message": "Таск закрыт — верните его на доску"},
            status=409,
        )
    assignee = get_user_model().objects.filter(
        pk=user_id, is_active=True
    ).first()
    if assignee is None:
        return JsonResponse(
            {"ok": False, "message": "Пользователь не найден"}, status=404
        )
    with transaction.atomic():
        assigned = (
            AIDevTask.objects.filter(pk=task_id, closed_at__isnull=True)
            .update(taken_by=assignee, taken_at=timezone.now())
        )
        # Гонка: таск успели закрыть/переназначить — роль не трогаем.
        added = (
            ensure_task_developer(assignee, granted_by=request.user)
            if assigned else False
        )
    if not assigned:
        return JsonResponse(
            {"ok": False, "message": "Доска изменилась — обновите страницу"},
            status=409,
        )
        
    from ai.admin.emails.funcs import send_task_assign_notification
    send_task_assign_notification(task, assignee, request.user)
        
    return JsonResponse({
        "ok": True,
        "claimant": _claimant_display(assignee),
        "added_to_group": added,
    })


@require_POST
def admin_task_close_view(request, task_id):
    """Закрыть таск — увод с доски в архив «Закрытые», НЕ удаление.

    Права: суперюзер / action.task_close — ЛЮБОЙ таск; назначенный
    исполнитель (taken_by) — ТОЛЬКО свой.
    Строка остаётся: closed_at/closed_by ставятся, priority_no сбрасывается
    (номерное пространство вида освобождается целиком — закрытые никогда не
    конфликтуют с нумерацией и перенумерацией активных строк); taken_by/
    taken_at НЕ трогаются — в архиве видно «кто выполнил». Условный UPDATE:
    второй закрывающий получает 0 строк и 409 (гонка, как у claim).
    Если у исполнителя не осталось активных тасков, авто-роль «Разработчик»
    (выданная системой при поручении) снимается — ручное членство не трогается.
    Вернуть на доску — admin_task_reopen_view.
    """
    if not request.user.is_authenticated:
        return _forbid()
    task = AIDevTask.objects.filter(pk=task_id).only(
        "pk", "taken_by_id"
    ).first()
    if task is None:
        return JsonResponse({"ok": False, "message": "Таск не найден"}, status=404)
    can_close = (
        is_superuser_user(request.user)
        or user_has_key(request.user, "action.task_close")
        or task.taken_by_id == request.user.pk
    )
    if not can_close:
        return _forbid(
            "Закрыть таск может суперпользователь или назначенный разработчик"
        )
    closed = AIDevTask.objects.filter(
        pk=task_id, closed_at__isnull=True
    ).update(
        closed_at=timezone.now(), closed_by=request.user, priority_no=None,
    )
    if not closed:
        if not AIDevTask.objects.filter(pk=task_id).exists():
            return JsonResponse({"ok": False, "message": "Таск не найден"}, status=404)
        return JsonResponse({"ok": False, "message": "Таск уже закрыт"}, status=409)
    # Авто-роль «Разработчик»: таск закрыт — если у исполнителя не осталось
    # активных тасков, снять выданное системой членство (ручное не трогаем).
    # Best-effort: сбой снятия не должен превращать успешное закрытие в 500.
    if task.taken_by_id:
        try:
            assignee = get_user_model().objects.filter(
                pk=task.taken_by_id
            ).first()
            release_task_developer_if_idle(assignee)
        except Exception:  # noqa: BLE001 — статус таска уже сохранён
            logger.exception(
                "auto-developer release failed for user %s", task.taken_by_id
            )
    return JsonResponse({"ok": True})


@require_POST
def admin_task_reopen_view(request, task_id):
    """Вернуть закрытый таск на доску (суперюзер/action.task_close).

    Инверсия close (разработчик случайно закрыл таск или выполнил его не
    так, как нужно). «Вернуть» — одно действие, без выбора: исполнитель
    СОХРАНЯЕТСЯ (taken_by/taken_at не трогаются — таск сразу возвращается
    тому, кто его взял, пусть переделает). closed_at/closed_by сбрасываются;
    номер присваивается заново (max+1 внутри вида — закрытые номер не
    занимают, таск идёт в конец доски; гонка с созданием/возвратом на один
    max+1 → IntegrityError → честный 409). Исполнителю возвращается
    авто-роль «Разработчик», если её сняли при закрытии.
    """
    if not request.user.is_authenticated:
        return _forbid()
    if not (is_superuser_user(request.user) or user_has_key(request.user, "action.task_close")):
        return _forbid("Возвращать таски может только суперпользователь")
    task = AIDevTask.objects.filter(pk=task_id).only(
        "kind", "closed_at", "taken_by_id"
    ).first()
    if task is None:
        return JsonResponse({"ok": False, "message": "Таск не найден"}, status=404)
    if task.closed_at is None:
        return JsonResponse({"ok": False, "message": "Таск уже на доске"}, status=409)
    reopen_kwargs = {"closed_at": None, "closed_by": None, "priority_no": None}
    try:
        with transaction.atomic():
            next_no = (
                AIDevTask.objects.filter(kind=task.kind).aggregate(
                    max_no=Max("priority_no")
                )["max_no"] or 0
            ) + 1
            reopen_kwargs["priority_no"] = next_no
            reopened = AIDevTask.objects.filter(
                pk=task_id, closed_at__isnull=False
            ).update(**reopen_kwargs)
    except IntegrityError:
        return JsonResponse(
            {"ok": False, "message": "Доска изменилась — обновите страницу"},
            status=409,
        )
    if not reopened:
        # close/reopen успел кто-то другой между чтением строки и UPDATE —
        # вернуться на «уже на доске» нельзя, честный отказ.
        return JsonResponse({"ok": False, "message": "Таск уже закрыт"}, status=409)
    # Таск снова активен у того же исполнителя — вернуть ему авто-роль,
    # если её сняли при закрытии (best-effort, как в close).
    if task.taken_by_id:
        try:
            assignee = get_user_model().objects.filter(
                pk=task.taken_by_id
            ).first()
            ensure_task_developer(assignee)
        except Exception:  # noqa: BLE001 — таск уже на доске
            logger.exception(
                "auto-developer grant failed for user %s", task.taken_by_id
            )
    return JsonResponse({"ok": True})


@require_POST
def admin_direction_save_view(request):
    if not is_superuser_user(request.user):
        return _forbid("Управлять направлениями может только суперпользователь")
    label = (request.POST.get("label") or "").strip()
    code = (request.POST.get("code") or "").strip().lower()
    pk = request.POST.get("id")
    if not label:
        messages.error(request, "Название обязательно")
        return redirect("admin_directions")
    if pk:
        DevTaskDirection.objects.filter(pk=pk).update(label=label)
        messages.success(request, "Сохранено")
    else:
        if not code:
            code = re.sub(r"[^a-z0-9_-]+", "_", label.lower()).strip("_") or "dir"
        if not re.fullmatch(r"[a-z0-9_-]+", code):
            messages.error(request, "Код: только латиница, цифры, _ и -")
            return redirect("admin_directions")
        if DevTaskDirection.objects.filter(code=code).exists():
            messages.error(request, "Такой код уже есть")
            return redirect("admin_directions")
        last = DevTaskDirection.objects.order_by("-sort_order").first()
        DevTaskDirection.objects.create(
            code=code, label=label, sort_order=(last.sort_order + 1) if last else 1
        )
        messages.success(request, "Добавлено")
    return redirect("admin_directions")


@require_POST
def admin_direction_toggle_view(request):
    if not is_superuser_user(request.user):
        return _forbid("Управлять направлениями может только суперпользователь")
    obj = DevTaskDirection.objects.filter(pk=request.POST.get("id")).first()
    if not obj:
        messages.error(request, "Направление не найдено")
        return redirect("admin_directions")
    obj.is_active = not obj.is_active
    obj.save(update_fields=["is_active"])
    messages.success(request, "Направление показано" if obj.is_active else "Направление скрыто")
    return redirect("admin_directions") 

@require_GET
def admin_directions_view(request):
    if not is_superuser_user(request.user):
        return _forbid("Управлять направлениями может только суперпользователь")
    active_directions = DevTaskDirection.objects.filter(is_active=True).order_by("label")
    hidden_directions = DevTaskDirection.objects.filter(is_active=False).order_by("label")
    context = {
            **ai_admin_site.each_context(request),
            "title": "Направления работы",
            "active_directions": active_directions,
            "hidden_directions": hidden_directions,
        }
    return TemplateResponse(request, "admin/ai/directions.html", context)