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
from .permissions import can_access_pinned_runs
from .site import ai_admin_site

PINNED_RUNS_URL = "/ai/admin/pinned-runs/"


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
            "log__duration_seconds",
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
    for entry in entries:
        row = entry["row"]
        row_pins = pins_by_log.get(row["id"], [])
        row["is_own"] = any(p.user_id == request.user.pk for p in row_pins)
        row["pin_authors"] = ", ".join(
            _pin_author_name(p.user) for p in row_pins
        )

    # Порядок страницы — по дате закрепления (AIPinnedBatchRun.ordering),
    # а не по sent_at строк.
    order = {pin.log_id: index for index, pin in enumerate(pins)}
    entries.sort(key=lambda entry: order.get(entry["row"]["id"], 0))

    context = {
        **ai_admin_site.each_context(request),
        "title": "Избранное",
        "entries": entries,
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