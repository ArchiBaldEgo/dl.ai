"""Закреплённые завершённые пакетные прогоны (персональные закладки журнала).

По ТЗ: ссылка в навигации под «Настройкой ИИ-приложения» — страница
«Закреплённые пакетные решения», где хранятся закреплённые завершённые
пакетные прогоны. Закрепление (★) выполняется из журнала запросов и из
блока «Последние пакетные решения» на «Настройке ИИ-приложения».

Права — как у журнала плюс ключ page.pinned_runs (can_access_pinned_runs): закрепить можно только доступную
самому пользователю запись журнала, поэтому чужие прогоны в закладки
не попадают.

Страница «Закреплённые...» при этом ОБЩАЯ: у всех с доступом один список
закреплений всех участников (с авторами); открепить можно только своё.
Смотреть результаты закреплённых чужих прогонов может КАЖДЫЙ с доступом
(в том числе промпт-разработчик со скупом «только свои» — ТЗ 2026-10-19:
закреплённые решения — общая витрина): строке всегда проставляется
snapshot_url, а ``admin_batch_snapshot_view`` отдаёт снапшот закреплённой
записи даже когда обычный скуп журнала её прячет (и только закреплённую).
"""

from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.template.response import TemplateResponse

from ..models import AIModelTestRun, AIPinnedBatchRun, PromptLabRun
from .request_logs import (
    MOSCOW_TZ,
    _batch_run_id_from_log,
    _get_scoped_log,
    _is_batch_solve_log,
    _is_lab_run_log,
    _lab_run_id_from_log,
    _pin_author_name,
    build_journal_rows,
)
from .permissions import can_access_pinned_runs, is_superuser_user
from .site import ai_admin_site

PINNED_RUNS_URL = "/ai/admin/pinned-runs/"

# Четыре вкладки «Избранного»: режим (решение/поиск ошибок) × язык (АСМ/C-MPA).
# Язык берём из строки журнала (у lab-прогонов — снимок прогона либо группы
# его кейсов); неизвестный/пустой язык считаем C-MPA (основной для поиска
# ошибок), ассемблер узнаём по названию.
PINNED_TABS = (
    ("solve_asm", "«Реши задачу» АСМ"),
    ("solve_cmpa", "«Реши задачу» С-МПА"),
    ("find_asm", "«В чём Ошибка» АСМ"),
    ("find_cmpa", "«В чём Ошибка» С-МПА"),
)
_ASM_MARKERS = ("ассемблер", "assembler", "i8086", "i86", "asm")


def _pinned_tab(entry):
    """Вкладка для записи «Избранного» (см. PINNED_TABS)."""
    is_lab = bool(entry.get("is_lab"))
    # Язык, выбранный при запуске (log), надёжнее, чем вычисленный по
    # расширению первого результата (строка может быть без результатов).
    language = (getattr(entry.get("log"), "programming_language_name", "") or "").strip()
    if not language or language == "—":
        language = ((entry.get("row") or {}).get("programming_language_name") or "").strip()
    is_asm = any(marker in language.casefold() for marker in _ASM_MARKERS)
    if is_lab:
        return "find_asm" if is_asm else "find_cmpa"
    return "solve_asm" if is_asm else "solve_cmpa"


def admin_pinned_runs_view(request):
    """Страница «Закреплённые пакетные решения» (навигация под «Настройкой»).

    Общий вид: у каждого, кто имеет доступ к странице (стафф/суперюзеры/
    разработчики промтов — тот же guard, что у журнала), список закреплений
    ОДИН на всех — видны закрепления всех участников с авторами. Открепить
    (★) можно только своё закрепление; чужое показывается меткой «★ автор».
    Развёрнуть (смотреть результаты) чужой закреплённый прогон может каждый
    с доступом — закреплённые решения являются общей витриной (ТЗ 2026-10-19).
    """
    if not can_access_pinned_runs(request):
        return HttpResponseForbidden("Access denied")

    # .only() — только поля, которые реально читает страница и построитель
    # строк (log.message нужен легаси-записям без batch_run_id; тяжёлые
    # request_text/response_text/error_message не грузим). Свои закрепления
    # известны из этой же выборки — передаём их в построитель строк, чтобы он
    # не делал второй запрос к AIPinnedBatchRun.
    pins = list(
        AIPinnedBatchRun.objects.select_related("log", "user")
        .only(
            "log_id", "user_id",
            "log__id", "log__batch_run_id", "log__lab_run_id", "log__message",
            "log__sent_at", "log__received_at", "log__user_full_name",
            "log__username", "log__external_user_id", "log__status", "log__mode",
            "log__prompt_id", "log__prompt_name", "log__model_names",
            "log__programming_language_name", "log__duration_seconds",
            "user__id", "user__username", "user__first_name", "user__last_name",
        )
        .order_by("-created_at", "-id")
    )
    logs = [pin.log for pin in pins]
    # Страница общая для batch-решений и прогонов «Пакетного поиска ошибок»:
    # build_journal_rows сам решает, каким партиалом рисовать строку.
    entries = build_journal_rows(request, logs)

    # Пины по логу — один проход. Открепление — только своё; СМОТРЕТЬ чужие
    # закреплённые прогоны может каждый с доступом (общая витрина).
    pins_by_log = {}
    for pin in pins:
        pins_by_log.setdefault(pin.log_id, []).append(pin)
    can_unpin_others = is_superuser_user(request.user)
    for entry in entries:
        row = entry["row"]
        row_pins = pins_by_log.get(row["id"], [])
        row["is_own"] = any(p.user_id == request.user.pk for p in row_pins)
        row["pin_authors"] = ", ".join(
            _pin_author_name(p.user) for p in row_pins
        )
        # Суперюзер видит у каждого закрепа кнопку «снять» (в т.ч. чужой).
        row["pin_items"] = [
            {
                "id": pin.id,
                "user_id": pin.user_id,
                "author": _pin_author_name(pin.user),
                "is_own": pin.user_id == request.user.pk,
            }
            for pin in row_pins
        ]
        row["can_unpin_others"] = can_unpin_others

    # Порядок страницы — по дате закрепления (AIPinnedBatchRun.ordering),
    # а не по sent_at строк.
    order = {pin.log_id: index for index, pin in enumerate(pins)}
    entries.sort(key=lambda entry: order.get(entry["row"]["id"], 0))

    # 4 вкладки: «Реши задачу»/«В чём Ошибка» × АСМ/С-МПА. Существующие
    # закрепы раскладываются по языку автоматически — отдельной миграции нет.
    counts = {key: 0 for key, _label in PINNED_TABS}
    for entry in entries:
        entry["pinned_tab"] = _pinned_tab(entry)
        counts[entry["pinned_tab"]] += 1

    valid_tabs = {key for key, _label in PINNED_TABS}
    selected_tab = (request.GET.get("tab") or "").strip()
    if selected_tab not in valid_tabs:
        # По умолчанию — первая непустая вкладка, иначе первая.
        selected_tab = next(
            (key for key, _label in PINNED_TABS if counts[key]),
            PINNED_TABS[0][0],
        )
    entries = [entry for entry in entries if entry["pinned_tab"] == selected_tab]
    pinned_tabs = [
        {
            "key": key,
            "label": label,
            "count": counts[key],
            "active": key == selected_tab,
            "url": f"{PINNED_RUNS_URL}?tab={key}",
        }
        for key, label in PINNED_TABS
    ]

    context = {
        **ai_admin_site.each_context(request),
        "title": "Избранное",
        "entries": entries,
        "pinned_tabs": pinned_tabs,
        "selected_tab": selected_tab,
        # Совместимость со старыми тестами/потребителями контекста.
        "rows": [entry["row"] for entry in entries],
        "moscow_tz": MOSCOW_TZ,
    }
    return TemplateResponse(request, "admin/ai/pinned_runs.html", context)


def admin_pinned_run_toggle_view(request, log_id):
    """Закрепить / открепить batch-прогон журнала (★, AJAX POST).

    Закреплять можно только: доступную запись журнала, пакетный прогон
    (source=arm), у которого прогон есть в БД и уже завершён (running
    закреплять нельзя — «закреплённые ЗАВЕРШЁННЫЕ пакетные решения»).
    Повторный вызов снимает закрепление.
    """
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "Метод не поддерживается"}, status=405)
    if not can_access_pinned_runs(request):
        return HttpResponseForbidden("Access denied")

    log, error = _get_scoped_log(request, log_id)
    if log is None:
        return error

    # Суперюзер может снять чужое закрепление конкретного пользователя:
    # страница присылает pin_id (кнопка «× автор» рядом с ★).
    pin_id = (request.POST.get("pin_id") or "").strip()
    if pin_id:
        if not is_superuser_user(request.user):
            return JsonResponse(
                {"ok": False, "message": "Снимать чужие закрепления может только суперюзер"},
                status=403,
            )
        try:
            pin_pk = int(pin_id)
        except (TypeError, ValueError):
            return JsonResponse(
                {"ok": False, "message": "Некорректное закрепление"},
                status=400,
            )
        pin = AIPinnedBatchRun.objects.filter(pk=pin_pk, log=log).first()
        if pin is None:
            return JsonResponse(
                {"ok": False, "message": "Закрепление не найдено"},
                status=404,
            )
        removed_user_id = pin.user_id
        pin.delete()
        return JsonResponse({
            "ok": True,
            "pinned": False,
            "removed_pin_id": pin_pk,
            "removed_user_id": removed_user_id,
        })

    is_batch = _is_batch_solve_log(log)
    is_lab = _is_lab_run_log(log)
    if not (is_batch or is_lab):
        return JsonResponse(
            {"ok": False, "message": "Закреплять можно только пакетные прогоны"},
            status=400,
        )

    existing = AIPinnedBatchRun.objects.filter(user=request.user, log=log).first()
    if existing:
        existing.delete()
        return JsonResponse({"ok": True, "pinned": False})

    if is_batch:
        run_hex = _batch_run_id_from_log(log)
        run = AIModelTestRun.objects.filter(run_id=run_hex).first() if run_hex else None
        if run is None:
            return JsonResponse(
                {"ok": False, "message": "Прогон стёрт из БД — закреплять нечего"},
                status=400,
            )
        if run.status == AIModelTestRun.STATUS_RUNNING:
            return JsonResponse(
                {"ok": False, "message": "Прогон ещё выполняется — закреплять можно только завершённые"},
                status=400,
            )
    else:
        lab_run = PromptLabRun.objects.filter(
            run_id=_lab_run_id_from_log(log),
        ).only("status").first()
        if lab_run is None:
            return JsonResponse(
                {"ok": False, "message": "Прогон стёрт из БД — закреплять нечего"},
                status=400,
            )
        if lab_run.status in (
            PromptLabRun.STATUS_RUNNING, PromptLabRun.STATUS_PAUSED,
        ):
            return JsonResponse(
                {"ok": False, "message": "Прогон ещё выполняется — закреплять можно только завершённые"},
                status=400,
            )

    AIPinnedBatchRun.objects.create(user=request.user, log=log)
    return JsonResponse({"ok": True, "pinned": True})