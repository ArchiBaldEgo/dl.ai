"""ARM (AI Run Manager) — запуск и мониторинг тестирования AI-моделей.

Поддерживает два режима:
- Single (find-error): одна модель × один запрос, результаты в памяти и в БД.
- Batch (solve): набор задач × набор моделей, с проверкой через DL API
  (отправка кода на dl.gsu.by) или через difflib-сравнение с образцовым решением.

In-memory job-словарь (_jobs) хранит живой прогресс; AIModelTestRun/AIModelTestResult
в БД — источник правды для завершённых прогонов. Старые job-ы чистятся через
_prune_old_jobs (TTL 6 часов).
"""

import copy
import json
import logging
import os
import threading
import time
import uuid
from datetime import timedelta
from time import perf_counter

logger = logging.getLogger(__name__)

from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.db import close_old_connections
from django.db.models import Q, Value
from django.db.models.functions import Coalesce, Length
from django.utils import timezone

# Хелперы распознавания прозы/кода живут в services/code_carver.py
# (services — их домен по CLAUDE.md); ре-экспорт для совместимости.
from ai.services.code_carver import (  # noqa: E402
    FENCED_BLOCK_RE,
    UNCLOSED_FENCE_RE,
    _PROSE_WORD_RE,
    _THINK_RE,
    _is_prose_sentence,
    _is_trailing_prose,
    _line_is_code,
    _looks_like_code,
    _looks_like_prose,
    _mid_prose_lines,
    _scan_comment_spans,
    _strip_think_blocks,
    _trim_prose_tail,
    collapse_duplicated_asm_answer,
    has_language_marker,
    language_code_incomplete,
)
from django.utils.html import strip_tags

from ai.model_clients.exceptions import humanize_model_error
from ai.model_clients import is_output_truncated, get_no_think_handler
from ai.services.task_registry import dl_path_folder, dl_task_url
from ai.services.dl_test_data import fetch_failed_test_data, parse_dl_test_data
from ai.services.prompt_debug import is_fixed as _is_prompt_debug_fixed
from ai.services.prompt_debug import payload_state as _prompt_debug_payload_state
from ai.core.i18n import get_ui_language_suffix
from ai.services.model_health import get_runtime_model_handlers, is_arm_solve_model
from ai.models import AIModelTestResult, AIModelTestRun, AIRequestLog, ArmPromptBinding, ExternalDLAccount, Task


User = get_user_model()

# In-memory хранилище активных и завершённых job-ов. Ключ — run_id (UUID hex).
_jobs_lock = threading.Lock()
_jobs = {}
# Максимальное время хранения завершённого job-а в памяти (6 часов).
_MAX_JOB_AGE_SECONDS = 6 * 60 * 60


def _prune_old_jobs(now_ts):
    """Удаляет завершённые job-ы старше _MAX_JOB_AGE_SECONDS из памяти."""
    stale_job_ids = []
    for run_id, job in _jobs.items():
        if job.get("status") not in {"completed", "failed"}:
            continue
        updated_at_ts = float(job.get("updated_at_ts") or now_ts)
        if now_ts - updated_at_ts > _MAX_JOB_AGE_SECONDS:
            stale_job_ids.append(run_id)

    for run_id in stale_job_ids:
        _jobs.pop(run_id, None)


def _to_int(value, default=0):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _to_float(value, default=0.0):
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _extract_model_response(response):
    """Текст ответа и токены ОТВЕТА из кортежа хендлера.

    Контракт хендлера: ``(content, completion_tokens, is_error, cut_flag,
    prompt_tokens)`` — 5-й элемент (prompt_tokens) добавлен для учёта
    токенов (prompt + completion) и НЕ сдвигает прежние позиции.
    """
    if isinstance(response, tuple):
        response_text = response[0] if len(response) > 0 else ""
        tokens = _to_int(response[1] if len(response) > 1 else 0)
        return str(response_text or ""), tokens

    return str(response or ""), 0


def _extract_prompt_tokens(response) -> int:
    """Токены ПРОМПТА из кортежа хендлера (5-й элемент).

    Провайдеры, не отдающие usage (web-пулы), дают 0 — на странице «Контроль
    токенов» такие строки честно помечаются «учёт недоступен».
    """
    if isinstance(response, tuple) and len(response) > 4:
        return _to_int(response[4])
    return 0


def _extract_cached_prompt_tokens(response) -> int:
    """Кэшированные токены промпта (6-й элемент, опционально — Ollama)."""
    if isinstance(response, tuple) and len(response) > 5:
        return _to_int(response[5])
    return 0


def _clean_model_text(response_text, file_extension=""):
    """Текст ответа модели для отчёта и извлечения кода.

    Единая гигиена: strip_tags + вырезание think-блоков (+ безопасное
    схлопывание склеенного «черновик + финал» у i8086 — веб-пулы отдают
    размышления и ответ без разделителя, и код в «Полном ответе модели»
    дублировался). Пустая строка — ответа нет (плейсхолдер ставит вызывающий,
    чтобы залогировать случай).
    """
    cleaned = strip_tags(_strip_think_blocks(response_text)).strip()
    if cleaned and file_extension in (".i86", ".asm"):
        cleaned = collapse_duplicated_asm_answer(cleaned)
    return cleaned


def _is_model_error(response):
    """Handler'ы возвращают (content, tokens, is_error) — возвращаем флаг ошибки."""
    if isinstance(response, tuple) and len(response) > 2:
        return bool(response[2])
    return False


def _response_cut_flag(response):
    """4-й элемент handler-кортежа (провайдер сам сказал «длина обрезана»).

    Ollama отдаёт done_reason != "stop" (наш num_predict или скрытый потолок
    шлюза). Провайдеры без этого сигнала возвращают 3-кортеж — False; там
    обрез ловится по токенам (model_clients.is_output_truncated).
    """
    if isinstance(response, tuple) and len(response) > 3:
        return bool(response[3])
    return False


# ---------------------------------------------------------------------------
# Batch-solve ARM: grading + solve-prompt + DL sample extraction.
#
# Grading is intentionally approximate: the model's solution is compared to the
# DL sample solution by normalized text similarity (difflib ratio), NOT by
# running the code. A semantically-correct but stylistically-different solution
# may be marked FAILED. This is reflected in the UI.
# ---------------------------------------------------------------------------

# Grading helpers (normalization + difflib ratio) live in the shared grading
# module and are re-exported here so legacy ``from ai.runners.arm_runner import ...`` stays
# valid (ai/tests/ imports grade_solution / normalize_solution).
from ai.services.grading import (
    SOLVE_RATIO_THRESHOLD,
    grade_solution,
    normalize_solution,
)

# Вердикты DL живут в dl_api_client (dl_verdict_from_comment) — единственный
# источник (DRY); здесь только алиасы под исторические локальные имена.
from ai.integrations.dl_api_client import (  # noqa: E402
    DL_REASON_COMPILE_ERROR as _REASON_COMPILE_ERROR,
    DL_REASON_UNDEFINED as _REASON_UNDEFINED,
    DL_REASON_WRONG_ANSWER as _REASON_WRONG_ANSWER,
    DL_VERDICT_FAILED as _VERDICT_FAILED,
    DL_VERDICT_SOLVED as _VERDICT_SOLVED,
    build_dl_file_name as _build_dl_file_name,
    dl_failed_test_number_from_comment as _dl_failed_test_number,
    dl_failure_reason_from_comment as _failure_reason_from_dl_comment,
    dl_verdict_from_comment as _verdict_from_dl_comment,
)

_VERDICT_SKIPPED = "skipped"

# Причины сбоя пары (ортогональны вердикту). Значения совпадают с
# AIModelTestResult.FAILURE_REASON_CHOICES — источник истины там, здесь
# алиасы для кода прогона (как вердикты выше).
_REASON_MODEL_ERROR = "model_error"
_REASON_NO_CODE = "no_code"
_REASON_SKIPPED = "skipped"
# DL отклонил отправку решения (HTTP 401 — сессия DLSID истекла).
_REASON_DL_UNAUTHORIZED = "dl_unauthorized"

# Подсказка оператору при 401 от DL: что именно произошло и что делать.
DL_UNAUTHORIZED_HINT = (
    "сессия DL истекла — обновите DLSID и перезапустите прогон"
)

# Лимит позиций в строке «Ошибки по темам» (остальное — «+ ещё N»):
# отчёт не должен разбухать на больших прогонах.
_REPORT_ERRORS_ITEM_CAP = 6

# Сколько попыток вызова модели делаем при «Сбое ответа модели»
# (таймаут/401/429/провайдер упал). ТЗ: «вывести сначала, что сбой, и потом
# сразу переслать, и так 5 раз» — сбой печатается в журнал прогона, запрос
# пересылается немедленно, всего до 5 попыток.
_MODEL_ERROR_MAX_ATTEMPTS = 5

# Тяжёлые поля batch-результата (тело ответа): не встраиваются в снапшот
# страницы / поллинга (light-режим), подтягиваются по AJAX при раскрытии
# строки (см. _light_batch_result_item / admin_arm_solve_result_body_view).
# dl_test_data — данные КАЖДОГО проваленного теста (до _TEST_DATA_MAX_TESTS
# записей по 2 файла): в снапшоте большого прогона это десятки мегабайт на
# поллинг, а видны они только в раскрытой карточке — туда их и отдаём.
_BATCH_LAZY_BODY_KEYS = (
    "raw_response", "code", "short_response", "dl_comment", "dl_error",
    "dl_test_data",
    # Отладка промтов: попытки + тексты дополнений + комментарии DL каждой
    # попытки — такие же тяжёлые тела, грузятся при раскрытии строки.
    "prompt_debug",
)


def _resolve_batch_prompt(task, fallback_language_id, cache):
    """Промпт одной задачи: привязка ArmPromptBinding по её теме.

    Вызывается, когда у прогона нет явного промпта («По привязке» на
    форме): тема определяется per-task из ветки DL (ensure_task → Task.topic).
    Резолв кэшируется по (язык, тема) — ``cache`` живёт в рамках прогона.
    Возвращает pk Prompt или None (нет привязки → задача без промпта).

    Язык резолва — выбранный на форме прогона (``fallback_language_id``):
    одна и та же задача DL-дерева решается на разных языках курса
    «[Ассемблер i8086, C-MPA]», и привязки задаются per-язык. Язык самой
    Task — лишь авто-определение (может остаться от предыдущего прогона
    на другом языке), поэтому он только fallback, а не приоритет.
    """
    lang_id = fallback_language_id or task.programming_language_id
    key = (lang_id, task.topic_id)
    if key not in cache:
        binding = ArmPromptBinding.resolve(
            programming_language_id=lang_id,
            topic_id=task.topic_id,
            mode=ArmPromptBinding.MODE_SOLVE,
        )
        cache[key] = (
            binding.prompt_id
            if binding and binding.prompt.mode == ArmPromptBinding.MODE_SOLVE
            else None
        )
    return cache[key]


# Требование «без комментариев» — во ВСЕ сообщения пакетного решения
# (/arm/solve/), поверх привязки/базовой инструкции. Язык приписки — язык UI
# прогона (сразу после get_language_instruction модель обязана отвечать на
# том же языке). Комментарии внутри кода ломают стиль решения и путают
# студентов.
_NO_COMMENTS_INSTRUCTION = {
    "ru": "Не добавляй никаких комментариев в код — выведи только чистый код решения.",
    "en": "Do not add any comments to the code — output only the clean solution code.",
    "fr": "N'ajoute aucun commentaire au code — produis uniquement le code propre de la solution.",
}

# Запрет рассуждений: flash-модели (DeepSeek) выливают chain-of-thought в
# content, рассуждения сжигают бюджет генерации (num_predict) — ответ обрезан
# до кода («Функция main() не определена»). Приписывается ко ВСЕМ solve-
# сообщениям батча поверх _NO_COMMENTS_INSTRUCTION.
_NO_RAMBLE_INSTRUCTION = {
    "ru": "Не расписывай ход рассуждений и промежуточные вычисления — сразу выведи только финальный код решения.",
    "en": "Do not narrate your reasoning or intermediate arithmetic — output the final solution code immediately.",
    "fr": "Ne détaille ni ton raisonnement ni tes calculs intermédiaires — produis immédiatement le code final de la solution.",
}

# Контракт формата ответа: РОВНО ОДИН блок кода в ``` в самом конце. Без него
# flash/thinking-модели (GLM, DeepSeek) пишут черновики в оградах прямо в CoT,
# и извлечение утаскивало в DL черновик/обрывок вместо финальной программы
# (кейсы #2606800/#2606786/#2606762). Приписывается ПОСЛЕДНЕЙ строкой
# solve-сообщения — это финальная директива, важнее хвоста требований языка.
_OUTPUT_FENCE_INSTRUCTION = {
    "ru": (
        "Формат ответа: выведи ТОЛЬКО ГОТОВЫЙ (финальный) код решения — "
        "РОВНО ОДИН блок кода в тройных обратных кавычках (```) в самом конце "
        "сообщения. Внутри блока — только готовая программа, без комментариев "
        "и пояснений; кода вне блока не пиши вовсе; после закрывающих ``` не "
        "пиши ничего. Черновики и рассуждения в блок кода не включай."
    ),
    "en": (
        "Response format: output ONLY the FINAL (ready) solution code — "
        "EXACTLY ONE code block in triple backticks (```) at the very end of "
        "your message. Inside the block — only the finished program, with no "
        "comments or explanations; write no code outside the block; write "
        "nothing after the closing ```. Do not include drafts or reasoning in "
        "the code block."
    ),
    "fr": (
        "Format de réponse : produis UNIQUEMENT le code FINAL (prêt) de la "
        "solution — EXACTEMENT UN bloc de code entre triples backticks (```) "
        "tout à la fin de ton message. Dans le bloc — seulement le programme "
        "final, sans commentaires ni explications ; n'écris aucun code en "
        "dehors du bloc ; n'écris rien après les ``` fermants. N'inclus pas de "
        "brouillons ni de raisonnement dans le bloc de code."
    ),
}

# Приписка авто-ретрая обрезанной пары: ответ упёрся в потолок генерации
# (model_clients.is_output_truncated), код не успел родиться — один повторный
# вызов с прямой командой «только код».
_CUT_RETRY_INSTRUCTION = {
    "ru": "Твой предыдущий ответ был обрезан лимитом длины. Ни текста, ни вычислений, ни объяснений — выведи только окончательный код решения целиком, одним блоком в ``` … ``` без текста после него.",
    "en": "Your previous answer was cut off by the length limit. No text, no arithmetic, no explanations — output only the complete final solution code in a single ``` block with no text after it.",
    "fr": "Ta réponse précédente a été tronquée par la limite de longueur. Ni texte, ni calculs, ni explications — produis uniquement le code final complet de la solution en un seul bloc ``` sans texte après.",
}

# ── Память пакетного прогона + few-shot из кэша решённых задач ────────────
# Контекст между парами НЕ накапливается в истории провайдера (у каждой пары
# свой client_id): обогащаем сам промпт детерминированным, ограниченным
# блоком. Опыт — только последние пары этого прогона (без кода), пример —
# один ранее принятый код по теме из TaskSolution.
_BATCH_MEMORY_LIMIT = 5
_FEWSHOT_MAX_CHARS = 3000

_BATCH_MEMORY_HEADER = {
    "ru": "Опыт этого прогона: предыдущие задачи уже проверены на DL. Учитывай результаты, но каждую новую задачу решай самостоятельно.",
    "en": "Experience from this run: previous tasks have already been checked on DL. Take the results into account, but solve each new task independently.",
    "fr": "Expérience de cette exécution : les tâches précédentes ont déjà été vérifiées sur DL. Tiens compte des résultats, mais résous chaque nouvelle tâche toi-même.",
}
_BATCH_MEMORY_SOLVED = {"ru": "решена", "en": "solved", "fr": "résolue"}
_BATCH_MEMORY_FAILED = {"ru": "не решена", "en": "not solved", "fr": "non résolue"}

_FEWSHOT_HEADER = {
    "ru": "Пример ранее принятого решения по этой теме (для образца). НЕ КОПИРУЙ его — реши СВОЮ задачу самостоятельно; пример задаёт только стиль и структуру.",
    "en": "An example of a previously accepted solution for this topic (for reference). DO NOT COPY it — solve YOUR OWN task yourself; the example only shows style and structure.",
    "fr": "Exemple d'une solution déjà acceptée pour ce thème (à titre de référence). NE LE COPIE PAS — résous TA propre tâche toi-même ; l'exemple n'indique que le style et la structure.",
}


def _build_batch_memory_block(entries, ui_language="Русский"):
    """Блок «опыт этого прогона»: последние пары модели, без кода.

    ``entries`` — список ``{task_name, topic_name, solved,
    failure_reason_label}`` в порядке выполнения. Пустой список → "".
    """
    if not entries:
        return ""
    suffix = get_ui_language_suffix(ui_language)
    solved_label = _BATCH_MEMORY_SOLVED[suffix]
    failed_label = _BATCH_MEMORY_FAILED[suffix]
    lines = []
    for entry in entries[-_BATCH_MEMORY_LIMIT:]:
        task_name = (entry.get("task_name") or "").strip() or "—"
        topic_name = (entry.get("topic_name") or "").strip()
        if topic_name:
            task_name = f"{task_name} ({topic_name})"
        if entry.get("solved"):
            outcome = solved_label
        else:
            reason = (entry.get("failure_reason_label") or "").strip()
            outcome = f"{failed_label}: {reason}" if reason else failed_label
        lines.append(f"- {task_name} — {outcome}")
    return _BATCH_MEMORY_HEADER[suffix] + "\n" + "\n".join(lines)


def _build_fewshot_block(example, ui_language="Русский"):
    """Блок-пример кода из кэша решённых задач (``TaskSolution``) по теме.

    Код обрезается до ``_FEWSHOT_MAX_CHARS``; ограда ``~~~``, а не ``` —
    контракт ответа требует РОВНО ОДИН ```-блок в конце сообщения, пример не
    должен с ним путаться.
    """
    code = (getattr(example, "code", "") or "").strip()
    if not code:
        return ""
    if len(code) > _FEWSHOT_MAX_CHARS:
        code = code[:_FEWSHOT_MAX_CHARS].rstrip() + "\n…"
    suffix = get_ui_language_suffix(ui_language)
    return f"{_FEWSHOT_HEADER[suffix]}\n~~~\n{code}\n~~~"


def _inject_solve_context(message, context_block, ui_language="Русский"):
    """Вставить контекст ПЕРЕД финальной инструкцией формата ответа.

    Контракт «ровно один ```-блок в самом конце» обязан остаться последним,
    иначе память/few-shot ломают извлечение кода.
    """
    block = (context_block or "").strip()
    if not block:
        return message
    message = message or ""
    # Модельная часть solve-сообщения всегда английская (стабильный префикс
    # кэша) — маркер инструкции формата тоже английский.
    marker = _OUTPUT_FENCE_INSTRUCTION["en"]
    index = message.rfind(marker)
    if index == -1:
        return message.rstrip() + "\n\n" + block
    return message[:index].rstrip() + "\n\n" + block + "\n\n" + message[index:]


def _compose_solve_message(message, task_statement, prog_lang_name, topic_name, ui_language="Русский",
                           file_extension=""):
    """Дописать к тексту промпта приписки курса (общий хвост solve-сообщения).

    Поверх промпта — гарантия условия задачи, «без комментариев», «без
    рассуждений» и требования языка (services/language_requirements.py:
    массивы на 100 элементов, для i8086 — только инструкции 8086). Без них
    часть решений падает на DL с нераспознаваемой причиной.

    Вынесено из ``_build_solve_message``, чтобы «Отладка промтов» собирала
    сообщение с дополнениями промпта ТЕМ ЖЕ путём (DRY).
    """
    from ai.services.language_requirements import language_requirements

    message = message or ""
    # Модельная часть всегда английская: одинаковый префикс для кэша
    # провайдера у RU/EN/FR пользователей; ответ — код, язык вывода не нужен.
    # Гарантия полного входа: если выбранный шаблон промпта не содержал
    # плейсхолдер {message}, условие задачи могло потеряться — дописываем его
    # явно, чтобы модели всегда приходил полный текст задачи.
    if task_statement and task_statement.strip() and task_statement.strip() not in message:
        message = message.rstrip() + f"\n\nTask statement:\n{task_statement}"
    message += "\n" + _NO_COMMENTS_INSTRUCTION["en"]
    message += "\n" + _NO_RAMBLE_INSTRUCTION["en"]
    lang_req = language_requirements(
        prog_lang_name, file_extension=file_extension, ui_suffix="en",
    )
    if lang_req:
        message += "\n" + lang_req
    # Контракт формата — последней строкой: «ровно один ```-блок в конце».
    message += "\n" + _OUTPUT_FENCE_INSTRUCTION["en"]
    return message


#: Сентинел вместо условия задачи при вычислении общего префикса. В тексте
#: промптов/условий он не встречается, поэтому split даёт точную границу
#: «кэшируемая часть / условие задачи».
_SOLVE_PREFIX_SENTINEL = "\x00"


def _solve_cache_prefix(prog_lang_name, topic_name, ui_language, prompt_id,
                        file_extension="", prompt=None):
    """Общий (кэшируемый провайдером) префикс сообщения пары.

    Кэш промпта у провайдеров — ПРЕФИКСНЫЙ: у задач с одинаковым промптом он
    совпадает ровно до подстановки условия (``{message}``). Рендерим сообщение
    с сентинелом вместо условия и берём текст до него — так учитываются и
    ``{language}``/``{topic}``, и ``{message}`` в середине шаблона.
    """
    try:
        rendered = _build_solve_message(
            _SOLVE_PREFIX_SENTINEL, prog_lang_name, topic_name, ui_language,
            prompt_id, file_extension=file_extension, prompt=prompt,
        )
    except Exception:  # noqa: BLE001 — диагностика не должна ронять прогон
        logger.exception("ARM batch: префикс промпта не посчитан")
        return ""
    return rendered.split(_SOLVE_PREFIX_SENTINEL, 1)[0]


def _ollama_cache_stats_line(results) -> str:
    """Строка журнала прогона: фактический cache-hit Ollama (cached/prompt)."""
    cached = sum(_to_int((r or {}).get("tokens_cached")) for r in results or [])
    prompt = sum(_to_int((r or {}).get("tokens_prompt")) for r in results or [])
    if not cached and not prompt:
        return ""
    pct = int(round(100 * cached / prompt)) if prompt else 0
    return f"Ollama prefix-cache: из кэша {cached} из {prompt} токенов промпта ({pct}%)"


def _log_batch_cache_groups(run_id, groups):
    """Журнал прогона: сколько сообщения реально кэшируется по группам.

    Одна строка на группу задач с общим префиксом (до 5 групп): провайдер
    кэширует только префикс, поэтому «дешёвая» доля = prefix / всё сообщение.
    Маленькая доля — сигнал перенести ``{message}`` ближе к концу шаблона;
    сами промпты не переписываем.
    """
    shared = [
        (gid, group) for gid, group in groups.items() if group["count"] > 1
    ]
    shared.sort(key=lambda item: (-item[1]["count"], item[0]))
    for _gid, group in shared[:5]:
        avg_chars = group["message_chars"] / max(1, group["count"])
        pct = int(round(100 * group["prefix_len"] / max(1, avg_chars)))
        text = (
            f"Кэш промпта «{group['prompt_name'] or 'без промпта'}»: "
            f"{group['count']} задач, общий префикс ≈{pct}% сообщения"
        )
        if pct < 30:
            text += (
                " — условие задачи стоит рано в шаблоне; перенесите "
                + "{message}"
                + " ближе к концу, тогда кэшируется весь промпт"
            )
        _append_run_log(run_id, text)
    if len(shared) > 5:
        _append_run_log(
            run_id, f"…и ещё {len(shared) - 5} групп задач с общим промптом",
        )


def _build_solve_message(task_statement, prog_lang_name, topic_name, ui_language="Русский", prompt_id=None,
                         file_extension="", prompt=None):
    """Compose the solve prompt for one task.

    Промпт берётся только по явному ``prompt_id`` — это pk ``Prompt`` из
    суперпюзерской привязки ArmPromptBinding (mode=solve); ручного выбора и
    fallback'ов (topic-bound Prompt, SharedPrompt mode=solve) больше нет:
    нет привязки → прогон без промпта, только базовая инструкция.

    ``prompt`` — уже загруженный объект ``Prompt`` (снимок прогона): если
    передан, БД не дёргается. None — прежний путь по ``prompt_id``.
    """
    from ai.models import Prompt

    message = None
    if prompt is not None:
        message = prompt.get_effective_text(
            "English", prog_lang_name, topic_name, task_statement, ""
        )
    elif prompt_id:
        try:
            p = Prompt.objects.get(pk=int(prompt_id))
            message = p.get_effective_text(
                "English", prog_lang_name, topic_name, task_statement, ""
            )
        except (Prompt.DoesNotExist, ValueError):
            pass

    if not message:
        message = (
            f"Solve the programming problem in {prog_lang_name}. "
            f"Output only the final solution (code), without explanations. "
            f"Task statement: {task_statement}."
        )
    return _compose_solve_message(
        message, task_statement, prog_lang_name, topic_name,
        ui_language, file_extension=file_extension,
    )


def _build_summary(results):
    """Per-model aggregation: % solved (desc), avg duration (asc).

    For a single-message run each model has one result, so percent_solved is
    binary (100/0). The structure scales to batch runs (one result per task per
    model): solved = ok-count, total = result-count for that model.
    """
    by_model = {}
    for item in results:
        key = item.get("model_key") or item.get("model_title") or "?"
        bucket = by_model.setdefault(
            key,
            {
                "model_key": item.get("model_key", ""),
                "model_title": item.get("model_title", ""),
                "solved": 0,
                "total": 0,
                "durations": [],
                "tokens": 0,
            },
        )
        bucket["total"] += 1
        if item.get("status") == "ok":
            bucket["solved"] += 1
        bucket["durations"].append(_to_float(item.get("duration")))
        bucket["tokens"] += _to_int(item.get("tokens"))

    summary = []
    for bucket in by_model.values():
        total = bucket["total"] or 1
        durations = bucket["durations"] or [0.0]
        summary.append(
            {
                "model_key": bucket["model_key"],
                "model_title": bucket["model_title"],
                "solved": bucket["solved"],
                "total": bucket["total"],
                "percent_solved": round(bucket["solved"] / total * 100, 1),
                "avg_duration": round(sum(durations) / len(durations), 2),
                "tokens": bucket["tokens"],
            }
        )

    summary.sort(key=lambda row: (-row["percent_solved"], row["avg_duration"]))
    return summary


def _build_report(results):
    if not results:
        return None

    success_count = sum(1 for item in results if item.get("status") == "ok")
    error_count = len(results) - success_count
    tokens_total = sum(_to_int(item.get("tokens"), 0) for item in results)
    fastest = min(results, key=lambda item: _to_float(item.get("duration")))

    return {
        "models_total": len(results),
        "success_count": success_count,
        "error_count": error_count,
        "tokens_total": tokens_total,
        "fastest_model": fastest.get("model_title") or "-",
        "fastest_duration": _to_float(fastest.get("duration")),
        "summary": _build_summary(results),
    }


def _per_bucket(results, key_fn, label_fn):
    """Aggregate results into buckets (per-model or per-topic) for batch runs.

    Skipped verdicts are excluded from solved/total (no oracle), but their
    tokens still count. avg_duration is over the non-skipped results. Buckets
    are sorted by % solved desc, avg duration asc (mirrors _build_summary).
    """
    buckets = {}
    for item in results:
        verdict = item.get("verdict")
        key = key_fn(item)
        if key is None:
            continue
        bucket = buckets.setdefault(
            key,
            {
                "label": label_fn(item), "solved": 0, "total": 0,
                "durations": [], "tokens": 0, "running": 0,
            },
        )
        bucket["tokens"] += _to_int(item.get("tokens"))
        # Ещё решающаяся пара (промежуточная сводка): в total/процент не идёт,
        # иначе «Итог по моделям» показывал бы её как нерешённую.
        if item.get("_live"):
            bucket["running"] += 1
            continue
        if verdict == _VERDICT_SKIPPED:
            continue
        bucket["total"] += 1
        bucket["durations"].append(_to_float(item.get("duration")))
        if verdict == _VERDICT_SOLVED:
            bucket["solved"] += 1

    rows = []
    for key, bucket in buckets.items():
        total = bucket["total"] or 1
        durations = bucket["durations"] or [0.0]
        rows.append({
            # Ключ бакета — чтобы вызывающий мог довесить в строку счётчики
            # другого разреза (например «исправлено» у отладки промтов).
            "key": key,
            "label": bucket["label"],
            "solved": bucket["solved"],
            "total": bucket["total"],
            # Пары «в работе» — только в промежуточной сводке.
            "running": bucket["running"],
            "percent_solved": round(bucket["solved"] / total * 100, 1) if bucket["total"] else 0.0,
            "avg_duration": round(sum(durations) / len(durations), 2),
            "tokens": bucket["tokens"],
        })
    rows.sort(key=lambda row: (-row["percent_solved"], row["avg_duration"]))
    return rows


def _topic_bucket_key(item):
    """Ключ группировки по теме: ID темы (не название).

    Названия тем повторяются между языками (курс «[Ассемблер i8086, C-MPA]»
    держит по одной теме с одинаковым названием на язык) — группировка по
    названию сливала бы разные темы в одну строку отчёта. Без ID (тема не
    определена) ключ — пустая строка: такие пары попадают в отдельную
    строку с честной подписью (см. ``_topic_bucket_label``).
    """
    topic_id = item.get("topic_id")
    if topic_id is None:
        return ""
    return str(topic_id)


def _topic_bucket_label(item):
    """Подпись строки «по темам»: название темы, иначе — папка DL, иначе —
    по-человечески.

    Владелец отдельно просил убрать «Без темы» из отчёта: в прогоне должны
    быть видны ВСЕ задействованные темы. Тема без названия — это не
    «отсутствующая тема», а конкретная задача вне темы DL-дерева; подпись
    строится по ПАПКЕ DL (путь задачи в дереве: «Курс\\Папка\\Задача» →
    «Папка»), а только если пути нет — по языку/имени задачи.
    """
    name = (item.get("topic_name") or "").strip()
    if name:
        return name
    folder = dl_path_folder(item.get("tree_path") or "")
    if folder:
        return folder
    lang = (item.get("prog_lang_name") or "").strip()
    task_name = (item.get("task_name") or "").strip()
    if lang and task_name:
        return f"{task_name} ({lang})"
    if task_name:
        return task_name
    if lang:
        return f"Задачи без темы ({lang})"
    return "Задачи без темы"


def _topics_used(results):
    """Список всех тем, задействованных в прогоне (для отчёта и проверок).

    Возвращает ``[{"topic_id", "topic_name", "pairs", "solved"}]`` — по
    возрастанию числа пар (топ-частая тема первой). Темы без названия
    подписываются так же, как в строках отчёта.
    """
    buckets: dict = {}
    for item in results:
        key = _topic_bucket_key(item)
        bucket = buckets.setdefault(
            key,
            {
                "topic_id": item.get("topic_id"),
                "topic_name": _topic_bucket_label(item),
                "pairs": 0,
                "solved": 0,
            },
        )
        bucket["pairs"] += 1
        if item.get("verdict") == _VERDICT_SOLVED:
            bucket["solved"] += 1
    return sorted(buckets.values(), key=lambda b: (-b["pairs"], b["topic_name"]))


def _build_failure_reasons(results):
    """Секция «Сбои по причинам» отчёта пакетного прогона.

    Таксономия — из ``AIModelTestResult.FAILURE_REASON_CHOICES`` (единый
    источник): «сбой ответа модели», «не выкушен код», «ошибка компиляции»,
    «ошибка исполнения программы», «неправильный ответ» (+ честные «причина
    не распознана» / «пропущено»).
    Учитываются только пары с непустой причиной (у решённых пар причины
    нет). Проценты — от числа ВСЕХ пар прогона.
    """
    total = len(results)
    counts: dict = {}
    for item in results:
        reason = (item.get("failure_reason") or "").strip()
        if not reason:
            continue
        counts[reason] = counts.get(reason, 0) + 1
    rows = []
    for reason, count in counts.items():
        label = AIModelTestResult.FAILURE_REASON_LABELS.get(reason, reason)
        rows.append({
            "key": reason,
            "label": label,
            "count": count,
            "percent": round(count / total * 100, 1) if total else 0.0,
        })
    rows.sort(key=lambda row: (-row["count"], row["label"]))
    return rows


def _errors_bucket_key(item):
    """Ключ группировки строки «Ошибки по темам».

    Как и в «итоге по темам», темы группируются ПО ID (одинаковые названия
    у разных языков не сливаются). Если ID нет, но название есть — по
    названию; если нет и его — по ПАПКЕ DL (путь задачи в дереве), а без
    пути — по самой задаче.
    """
    topic_key = _topic_bucket_key(item)
    if topic_key:
        return "t:" + topic_key
    topic_name = (item.get("topic_name") or "").strip()
    if topic_name:
        return "n:" + topic_name.lower()
    folder = dl_path_folder(item.get("tree_path") or "")
    if folder:
        return "dl:" + folder.lower()
    return "task:" + str(item.get("task_node_id") or item.get("task_name") or "?")


def _prompt_debug_row_fixed(row):
    """«Исправлено» по строке результата — из полного payload'а ИЛИ из
    компактной сводки (лёгкий снапшот несёт только ``prompt_debug_state``)."""
    payload = row.get("prompt_debug")
    if isinstance(payload, dict) and payload:
        return _is_prompt_debug_fixed(payload)
    return bool((row.get("prompt_debug_state") or {}).get("fixed"))


def _prompt_debug_fixed_results(results):
    """Пары «сначала не прошло — после правки промпта прошло» (исправленные).

    Признак — ровно то, что просил оператор: первая попытка пары НЕ решена,
    итоговая попытка основного прохода решена, правки сохранены
    (``committed``). Проверочный проход в счёт не входит: у него своя
    статистика («проверка после правок» / «перестали решаться»), иначе одна
    и та же пара считалась бы исправленной дважды.
    """
    return [row for row in results or [] if _prompt_debug_row_fixed(row)]


def _prompt_debug_fixed_by_topic(fixed_results):
    """«Исправлено» по темам — та же форма, что ``errors_by_topic``."""
    buckets: dict = {}
    for row in fixed_results:
        key = _errors_bucket_key(row)
        payload = row.get("prompt_debug") or {}
        state = row.get("prompt_debug_state") or {}
        bucket = buckets.setdefault(
            key, {"count": 0, "items": [], "label": _topic_bucket_label(row)},
        )
        bucket["count"] += 1
        if len(bucket["items"]) >= _REPORT_ERRORS_ITEM_CAP:
            continue
        node_id = row.get("task_node_id")
        model_key = str(row.get("model_key") or "")
        bucket["items"].append(
            {
                "task": str(row.get("task_name") or ("#" + str(node_id or ""))),
                "model": str(row.get("model_title") or model_key or "?"),
                "attempts": (
                    len(payload.get("attempts") or [])
                    if payload else int(state.get("attempts") or 0)
                ),
                # В лёгком снапшоте payload'а нет — берём промпт самой строки.
                "prompt": str(payload.get("prompt_name") or row.get("prompt_name") or ""),
                "node_id": node_id,
                "model_key": model_key,
                "key": f"{node_id if node_id is not None else ''}:{model_key}",
            }
        )
    return [
        {
            "topic": bucket["label"],
            "count": bucket["count"],
            "items": bucket["items"],
            "hidden": bucket["count"] - len(bucket["items"]),
        }
        for _key, bucket in sorted(
            buckets.items(), key=lambda kv: (-kv[1]["count"], kv[1]["label"])
        )
    ]


def _build_batch_report(
    results, run_topic_id=None, run_topic_name=None, *, include_live=False,
):
    """Batch-solve report: per-model + per-topic tables + overall counters.

    Добавлено (2026-09): models_count / tasks_count (объём прогона из
    результатов) и errors_by_topic — нерешённые пары (failed/skipped),
    сгруппированные по темам с ограничением на количество позиций в строке
    (компактность отчёта на больших прогонах).

    Добавлено (2026-10): секция ``failure_reasons`` — таксономия сбоев
    («сбой ответа модели» / «не выкушен код» / «ошибка компиляции» /
    «ошибка исполнения программы» / «неправильный ответ»), см.
    AIModelTestResult.FAILURE_REASON_CHOICES.
    Темы группируются ПО ID темы (topic_id), а не по названию: названия
    совпадают у разных языков (i8086 / C-MPA), и без ID отчёт сливал бы их
    в одну строку. Тема без названия подписывается по-человечески, а не
    «Без темы»: в прогоне всегда видно, какие темы задействованы.

    ``run_topic_id``/``run_topic_name`` — тема, выбранная оператором на форме
    прогона. Пары, у которых собственную тему определить не удалось,
    наследуют её (ensure_task → fallback_topic_id) — в отчёте это отмечено
    полем ``run_topic``, чтобы было видно, что часть строк — не «своя» тема
    задачи, а запасная тема прогона.
    """
    # Незавершённые пары (флаг _live — пара ещё решается/в цикле попыток) в
    # ИТОГОВУЮ сводку не идут: их вердикт промежуточный. Промежуточная сводка
    # выполняющегося прогона (``include_live=True``) их учитывает отдельным
    # счётчиком ``running`` — иначе на прогоне, где все пары ещё в работе,
    # карточка «Сводка» пропадала бы с экрана.
    if not include_live:
        results = [r for r in results if not r.get("_live")]
    if not results:
        return None
    running = sum(1 for r in results if r.get("_live"))
    solved = sum(1 for r in results if r.get("verdict") == _VERDICT_SOLVED)
    failed = sum(1 for r in results if r.get("verdict") == _VERDICT_FAILED)
    skipped = sum(1 for r in results if r.get("verdict") == _VERDICT_SKIPPED)
    tokens_total = sum(_to_int(r.get("tokens")) for r in results)
    # Пары с обрезанным ответом (упор в потолок генерации провайдера —
    # is_output_truncated): видны бейджем «обрезан» и доступны в перезапуске
    # нерешённых пар.
    truncated_pairs = sum(1 for r in results if r.get("truncated"))

    per_model = _per_bucket(
        results,
        key_fn=lambda r: r.get("model_key") or r.get("model_title"),
        label_fn=lambda r: r.get("model_title") or r.get("model_key") or "?",
    )
    per_topic = _per_bucket(
        results,
        key_fn=_topic_bucket_key,
        label_fn=_topic_bucket_label,
    )

    # «Отладка промтов»: у моделей/тем показываем, сколько пар было
    # исправлено правкой промпта (первая попытка — провал, далее — решено).
    # Для пакетного прогона payload'ов нет, счётчик везде 0 и колонка не
    # рисуется.
    fixed_results = _prompt_debug_fixed_results(results)
    if fixed_results:
        for rows, key_fn in (
            (per_model, lambda r: r.get("model_key") or r.get("model_title")),
            (per_topic, _topic_bucket_key),
        ):
            counts: dict = {}
            for r in fixed_results:
                k = key_fn(r)
                if k is not None:
                    counts[k] = counts.get(k, 0) + 1
            for row in rows:
                row["fixed"] = counts.get(row.get("key"), 0)

    # Объём прогона: уникальные модели и задачи из результатов.
    models_count = len({r.get("model_key") or r.get("model_title") for r in results} - {None})
    tasks_count = len({r.get("task_node_id") for r in results if r.get("task_node_id")})

    # Ошибки по темам: пары с вердиктом «не решено» (failed) и «пропущено»
    # (не протестировано) — они и есть проблемы прогона. Items сокращаются
    # до _REPORT_ERRORS_ITEM_CAP позиций на тему (остальное — «+ ещё N»).
    # reasons — счётчики причин сбоя ВНУТРИ темы (компиляция / неверный
    # ответ / нет кода / сбой модели): по одной теме видно, ЧЕМ именно
    # не решено (владелец просил «посмотреть для каждой темы, какие были
    # ошибки»).
    errors_map: dict = {}
    for r in results:
        # Ещё решающаяся пара (промежуточная сводка) — не ошибка: вердикта у
        # неё пока нет.
        if r.get("_live"):
            continue
        verdict = r.get("verdict")
        if verdict in (_VERDICT_SOLVED, None):
            continue
        key = _errors_bucket_key(r)
        bucket = errors_map.setdefault(
            key, {"count": 0, "items": [], "label": _topic_bucket_label(r), "reasons": {}}
        )
        bucket["count"] += 1
        reason = (r.get("failure_reason") or "").strip() or "undefined"
        bucket["reasons"][reason] = bucket["reasons"].get(reason, 0) + 1
        task_label = str(r.get("task_name") or ("#" + str(r.get("task_node_id") or "")))
        model_label = str(r.get("model_title") or r.get("model_key") or "?")
        if len(bucket["items"]) < _REPORT_ERRORS_ITEM_CAP:
            # Позиция — СТРУКТУРА: клиент делает из неё ссылку на карточку
            # пары в списке «Ответы моделей» (data-key = node_id:model_key)
            # и печатает причину сбоя прямо рядом с задачей.
            node_id = r.get("task_node_id")
            model_key = str(r.get("model_key") or "")
            bucket["items"].append(
                {
                    "task": task_label,
                    "model": model_label,
                    "reason": AIModelTestResult.FAILURE_REASON_LABELS.get(reason, reason),
                    # Номер проваленного теста (если вердикт DL его назвал) —
                    # показываем рядом с причиной: «какой тест упал».
                    "test_number": r.get("dl_test_number") or 0,
                    "node_id": node_id,
                    "model_key": model_key,
                    "key": f"{node_id if node_id is not None else ''}:{model_key}",
                }
            )
    errors_by_topic = [
        {
            "topic": bucket["label"],
            "count": bucket["count"],
            "items": bucket["items"],
            "hidden": bucket["count"] - len(bucket["items"]),
            "reasons": [
                {
                    "key": reason,
                    "label": AIModelTestResult.FAILURE_REASON_LABELS.get(reason, reason),
                    "count": count,
                }
                for reason, count in sorted(
                    bucket["reasons"].items(), key=lambda kv: (-kv[1], kv[0])
                )
            ],
        }
        for _key, bucket in sorted(
            errors_map.items(), key=lambda kv: (-kv[1]["count"], kv[1]["label"])
        )
    ]

    failure_reasons = _build_failure_reasons(results)

    # Подсказки оператору по итогам прогона (сейчас — протухшая сессия DL).
    hints = []
    if any((r.get("failure_reason") or "") == _REASON_DL_UNAUTHORIZED for r in results):
        hints.append(
            "Ошибка DL: send-solution: Не авторизован — сессия DL истекла, "
            "обновите DLSID и перезапустите прогон"
        )

    return {
        # Пары с итогом (в промежуточной сводке — без ещё решающихся).
        "total_pairs": len(results) - running,
        "solved": solved,
        "failed": failed,
        "skipped": skipped,
        # Пары «в работе» (промежуточная сводка живого прогона): показаны
        # отдельной строкой, в solved/failed не входят.
        "running": running,
        "truncated_pairs": truncated_pairs,
        "tokens_total": tokens_total,
        "per_model": per_model,
        "per_topic": per_topic,
        "models_count": models_count,
        "tasks_count": tasks_count,
        # Тема прогона (запасная тема для задач без своей) — см. докстринг.
        "run_topic": {
            "id": run_topic_id,
            "name": (run_topic_name or "").strip(),
        } if (run_topic_id or run_topic_name) else None,
        "errors_by_topic": errors_by_topic,
        "failure_reasons": failure_reasons,
        "hints": hints,
        "topics_used": _topics_used(results),
    }


def _attach_log_lines(report, log_lines):
    """Журнал прогона (сбои модели и повторы) — в отчёт.

    Отчёт может быть None (пустые результаты прогона) — тогда журнал
    некуда класть, но ломать нечего.
    """
    if report is None:
        return None
    report["log_lines"] = list(log_lines or [])
    return report


def _attach_run_meta(report, started_ts, finished_ts=None, now_ts=None):
    """Время прогона в отчёт (компактная карточка «Прогон» на фронте).

    started_ts/finished_ts — epoch-секунды (AIModelTestRun.started_at/
    finished_at или job created_at_ts/updated_at_ts). finished_ts None →
    прогон ещё идёт: длительность считается до now_ts (elapsed).
    """
    if report is None:
        return
    duration = None
    if started_ts:
        end = finished_ts if finished_ts else now_ts
        if end:
            duration = max(0.0, float(end) - float(started_ts))
    report["run_meta"] = {
        "started_at_ts": started_ts or None,
        "finished_at_ts": finished_ts,
        "duration_seconds": duration,
        "running": finished_ts is None,
    }


def _empty_interim_report():
    """Сводка живого прогона, у которого ещё нет ни одной строки.

    Карточка «Сводка» не должна исчезать с экрана на первых минутах прогона
    (пока не стартовала первая пара): показываем нули с плашкой «цифры
    промежуточные» вместо скрытия. Контракт — тот же, что у
    ``_build_batch_report``.
    """
    return {
        "total_pairs": 0,
        "solved": 0,
        "failed": 0,
        "skipped": 0,
        "running": 0,
        "truncated_pairs": 0,
        "tokens_total": 0,
        "per_model": [],
        "per_topic": [],
        "models_count": 0,
        "tasks_count": 0,
        "run_topic": None,
        "errors_by_topic": [],
        "failure_reasons": [],
        "hints": [],
        "topics_used": [],
    }


def _interim_live_report(job):
    """Промежуточный отчёт выполняющегося batch-прогона.

    «Сводка» не должна ждать финала: поллинг отдаёт отчёт по УЖЕ завершённым
    парам (job["results"]) на каждом тике, флаг interim=True — фронту рисовать
    плашку «цифры промежуточные». Итоговый отчёт (без interim) кладёт
    _finalize_batch_run. Rerun-прогоны сюда не попадают — у них свой отчёт в
    _rerun_snapshot. Пустые результаты → отчёт нулей (карточка «Сводки»
    остаётся на экране), кроме single-прогонов — у них сводки нет вовсе.
    """
    if job.get("run_type") not in (
        AIModelTestRun.RUN_TYPE_BATCH, AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
    ):
        return None
    results = _sort_results_fresh_first(job.get("results") or [])
    # include_live=True: пары, которые сейчас решаются, видны в сводке
    # отдельным счётчиком «в работе». Без этого на прогоне, где ни одна пара
    # ещё не завершилась, отчёт был None и карточка «Сводка» исчезала с
    # экрана — оператор читал это как «результаты пропали».
    report = _build_batch_report(
        results,
        run_topic_id=job.get("topic_id"),
        run_topic_name=job.get("topic_name"),
        include_live=True,
    )
    if report is None:
        report = _empty_interim_report()
    _attach_run_meta(report, job.get("created_at_ts"), None, now_ts=time.time())
    if job.get("run_type") == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG:
        _attach_prompt_debug_report(report, results)
    report["interim"] = True
    # Журнал прогона (сбои модели и повторы) — в отчёте, чтобы он был виден
    # и в живом поллинге, и в сохранённом отчёте.
    return _attach_log_lines(report, job.get("log_lines"))


def _update_job(run_id, **updates):
    progress = None
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return

        job.update(updates)
        job["updated_at_ts"] = time.time()
        progress = {
            "heartbeat_at": timezone.now(),
            "progress_done": int(job.get("completed_pairs") or 0),
            "progress_total": int(job.get("total_pairs") or 0),
            "current_task_name": str(job.get("current_task_name") or "")[:512],
            "current_model_key": str(job.get("current_model_key") or "")[:128],
        }
    # DB-снимок прогресса — для web, когда прогон выполняет отдельный worker
    # (в web нет in-memory job). Пишем вне _jobs_lock (лок нереентерабельный).
    if progress:
        try:
            AIModelTestRun.objects.filter(run_id=run_id).update(**progress)
        except Exception:  # noqa: BLE001 — прогресс не должен ронять прогон
            logger.exception("ARM: не удалось сохранить прогресс run %s", run_id)


def cancel_arm_run(run_id):
    """Request cancellation of a running ARM job — немедленный flip статуса.

    Помимо установки ``cancel_requested=True`` (кооперативная отмена для
    воркера), сразу переводит in-memory job и БД-прогон в ``cancelled``: UI
    перестаёт поллить и показывает «Прервано» в пределах одного цикла опроса,
    не дожидаясь завершения in-flight LLM/DL-вызова. Воркер после возврата
    блокирующего вызова увидит флаг, отбросит in-flight пару и не перетрёт
    ``cancelled`` обратно в ``completed`` (guard в finalize).

    Если in-memory job уже потерян (рестарт/падение воркера), а в БД прогон ещё
    STATUS_RUNNING — помечаем его CANCELLED с «Прервано пользователем».
    Возвращает True, если нашли живой job или осиротевший DB-прогон; False, если
    прогона нет вообще.
    """
    with _jobs_lock:
        job = _jobs.get(run_id)
        if job:
            job["cancel_requested"] = True
            job["cancelled"] = True
            job["status"] = "cancelled"
            job["updated_at_ts"] = time.time()

    # Немедленно фиксируем отмену в БД — фронтенд читает snapshot и выходит
    # из «выполняется» без ожидания in-flight вызова. Пауза тоже прерывается:
    # отмена работает и из паузы (worker на паузе увидит cancel_requested).
    _CANCELLABLE_STATUSES = [
        AIModelTestRun.STATUS_RUNNING,
        AIModelTestRun.STATUS_PAUSED,
    ]
    db_updated = 0
    if run_id:
        db_updated = AIModelTestRun.objects.filter(
            run_id=run_id, status__in=_CANCELLABLE_STATUSES
        ).update(
            status=AIModelTestRun.STATUS_CANCELLED,
            finished_at=timezone.now(),
            error_message="Прервано пользователем",
        )

    if job is not None:
        return True

    # In-memory job нет — возможно осиротевший прогон после рестарта.
    if not run_id:
        return False
    return db_updated > 0


def pause_arm_run(run_id):
    """Запросить паузу batch-прогона (кооперативно, на границе пар).

    ``pause_requested=True`` для воркера + немедленный flip БД в ``paused``
    (UI перестаёт показывать «выполняется» в пределах одного цикла опроса);
    текущая пара (LLM + DL + запись) доживает, новые не стартуют.
    Возвращает True для живого job; БД-прогон без job (рестарт) НЕ ставится
    на паузу — False: осиротевший прогон пометит orphan-детектор.
    """
    with _jobs_lock:
        job = _jobs.get(run_id)
        if job is not None:
            job["pause_requested"] = True
            job["paused"] = True
            job["status"] = "paused"
            job["updated_at_ts"] = time.time()

    if job is None:
        # Worker-прогон: локального job в web нет, пауза идёт через БД.
        run = AIModelTestRun.objects.filter(run_id=run_id).first()
        if run is None or run.executor != AIModelTestRun.EXECUTOR_WORKER:
            return False
        return AIModelTestRun.objects.filter(
            pk=run.pk, status=AIModelTestRun.STATUS_RUNNING,
        ).update(status=AIModelTestRun.STATUS_PAUSED) > 0

    AIModelTestRun.objects.filter(
        run_id=run_id, status=AIModelTestRun.STATUS_RUNNING
    ).update(status=AIModelTestRun.STATUS_PAUSED)
    return True


def resume_arm_run(run_id):
    """Снять паузу: воркер продолжит с СЛЕДУЮЩЕЙ пары; БД обратно в running."""
    with _jobs_lock:
        job = _jobs.get(run_id)
        if job is not None:
            job["pause_requested"] = False
            job["paused"] = False
            job["status"] = "running"
            job["updated_at_ts"] = time.time()

    if job is None:
        run = AIModelTestRun.objects.filter(run_id=run_id).first()
        if run is None or run.executor != AIModelTestRun.EXECUTOR_WORKER:
            return False
        return AIModelTestRun.objects.filter(
            pk=run.pk, status=AIModelTestRun.STATUS_PAUSED,
        ).update(status=AIModelTestRun.STATUS_RUNNING) > 0

    AIModelTestRun.objects.filter(
        run_id=run_id, status=AIModelTestRun.STATUS_PAUSED
    ).update(status=AIModelTestRun.STATUS_RUNNING)
    return True


def _db_run_status(run_id):
    """Статус ARM-прогона из БД (для worker без локального ``_jobs``)."""
    if not run_id:
        return ""
    return (
        AIModelTestRun.objects.filter(run_id=run_id)
        .values_list("status", flat=True)
        .first()
        or ""
    )


def _is_pause_requested(run_id):
    """Пауза запрошена: локальный флаг или DB-статус paused (worker)."""
    with _jobs_lock:
        job = _jobs.get(run_id)
        if job is not None and job.get("pause_requested", False):
            return True
    return _db_run_status(run_id) == AIModelTestRun.STATUS_PAUSED


def _wait_resume(run_id):
    """Сон на паузе (кооперативно, вне _jobs_lock — лок нереентерабелен).

    Возвращает True — продолжать цикл модели; False — отмена пришла на
    паузе (и в ожидании сна): цикл модели прерывается.
    """
    last_beat = 0.0
    while _is_pause_requested(run_id):
        now = time.monotonic()
        if now - last_beat > 30:
            AIModelTestRun.objects.filter(run_id=run_id).update(heartbeat_at=timezone.now())
            last_beat = now
        time.sleep(1.0)
        if _is_cancel_requested(run_id):
            return False
    return True


def _is_cancel_requested(run_id):
    """Отмена: локальный флаг или DB-статус cancelled (worker)."""
    with _jobs_lock:
        job = _jobs.get(run_id)
        if job is not None and job.get("cancel_requested", False):
            return True
    return _db_run_status(run_id) == AIModelTestRun.STATUS_CANCELLED


def _save_batch_task_solution(*, task, model, code, dl_comment, file_extension, topic_name,
                              task_prompt_id, prompt_name_cache, course_id, session_id,
                              created_by, external_user_id, programming_language_id,
                              test_log):
    """Сохранить решённую пару batch-прогона в кэш «Решённых задач».

    Обёртка над solution_cache.record_batch_solution (не бросает исключений).
    Возвращает True, если решение реально записано ("saved"); False — если
    пропущено (уже решено) или произошёл сбой.
    """
    from ai.services.solution_cache import record_batch_solution
    try:
        prompt_id = int(task_prompt_id) if task_prompt_id else None
    except (TypeError, ValueError):
        prompt_id, task_prompt_id = None, None
    prompt_name = ""
    if prompt_id:
        if prompt_id not in prompt_name_cache:
            prompt_name_cache[prompt_id] = _prompt_display_name(prompt_id)
        prompt_name = prompt_name_cache[prompt_id]
    outcome = record_batch_solution(
        node_id=task.node_id,
        programming_language_id=programming_language_id,
        file_extension=file_extension or "",
        code=code or "",
        dl_comment=dl_comment or "",
        model_key=model["key"],
        model_title=model["title"],
        topic_id=task.topic_id,
        topic_name=topic_name or "",
        prompt_id=prompt_id,
        prompt_name=prompt_name,
        course_id=course_id,
        created_by=created_by,
        external_user_id=external_user_id or "",
        session_id=session_id,
        test_log=test_log,
    )
    return outcome == "saved"


def _resolve_user(user_id):
    user = None
    username = ""
    external_id = ""
    full_name = ""
    try:
        user = User.objects.get(pk=user_id)
        username = user.username
        full_name = (user.get_full_name() or "").strip() or username
        try:
            external_id = user.external_dl_account.external_user_id
        except (ExternalDLAccount.DoesNotExist, AttributeError):
            external_id = username
    except User.DoesNotExist:
        pass
    return user, username, external_id, full_name


def _run_job_worker(
    run_id,
    message,
    selected_model_keys,
    user_id,
    *,
    programming_language_id=None,
    programming_language_name="",
    topic_id=None,
    topic_name="",
    prompt_id=None,
    prompt_name="",
    run_params=None,
):
    """Фоновый worker для single-run (find-error): последовательно вызывает модели.

    Создаёт AIModelTestRun и AIRequestLog в БД, перебирает модели по одной,
    сохраняет результат каждой в AIModelTestResult и в in-memory job.
    При evict (job удалён из памяти) — помечает прогон как failed в БД.
    ``run_params`` — снимок формы запуска (см. AIModelTestRun.run_params).
    """
    test_run = None
    log = None
    start_time = timezone.now()
    try:
        handlers = get_runtime_model_handlers()
        ordered_models = []
        for model_key in selected_model_keys:
            model_info = handlers.get(model_key)
            if model_info:
                ordered_models.append(
                    {
                        "key": model_key,
                        "title": model_info["title"],
                        "handler": model_info["handler"],
                    }
                )

        models_titles = [m["title"] for m in ordered_models]
        user, username, external_id, full_name = _resolve_user(user_id)

        test_run = AIModelTestRun.objects.create(
            run_id=run_id,
            user=user,
            status=AIModelTestRun.STATUS_RUNNING,
            started_at=start_time,
            message=message,
            total_models=len(ordered_models),
            programming_language_id=programming_language_id,
            programming_language_name=programming_language_name or "",
            topic_id=topic_id,
            topic_name=topic_name or "",
            prompt_id=prompt_id,
            prompt_name=prompt_name or "",
            run_params=run_params or {},
        )

        log = AIRequestLog.objects.create(
            user=user,
            username=username,
            external_user_id=external_id,
            user_full_name=full_name,
            source=AIRequestLog.SOURCE_ARM,
            mode=AIRequestLog.MODE_ARM,
            sent_at=start_time,
            model_names=models_titles,
            message=message,
            programming_language_id=programming_language_id,
            programming_language_name=programming_language_name or "",
            topic_id=topic_id,
            topic_name=topic_name or "",
            prompt_id=prompt_id,
            prompt_name=prompt_name or "",
        )

        if not ordered_models:
            _update_job(
                run_id,
                status="failed",
                error_message="Выбранные модели недоступны. Обновите список и попробуйте снова.",
                current_model_key="",
                current_model_title="",
            )
            end_time = timezone.now()
            AIRequestLog.objects.filter(pk=log.pk).update(
                received_at=end_time,
                duration_seconds=0,
                status=AIRequestLog.STATUS_ERROR,
                error_message="Выбранные модели недоступны",
            )
            AIModelTestRun.objects.filter(pk=test_run.pk).update(
                status=AIModelTestRun.STATUS_FAILED,
                finished_at=end_time,
            )
            return

        total = len(ordered_models)
        _update_job(
            run_id,
            total_models=total,
            current_model_key=ordered_models[0]["key"],
            current_model_title=ordered_models[0]["title"],
        )

        for index, model in enumerate(ordered_models, start=1):
            started = perf_counter()

            try:
                response = async_to_sync(model["handler"])(
                    message,
                    f"admin-{user_id}-{model['key']}-{run_id}",
                )
                response_text, tokens = _extract_model_response(response)
                prompt_tokens = _extract_prompt_tokens(response)
                # Флаг обреза по факту (tokens упёрся в потолок провайдера).
                # У ошибочного вызова флага нет — это другой вид сбоя.
                single_truncated = (
                    not _is_model_error(response)
                    and (
                        is_output_truncated(model["key"], tokens)
                        or _response_cut_flag(response)
                    )
                )

                cleaned_text = strip_tags(_strip_think_blocks(response_text)).strip()
                if not cleaned_text:
                    cleaned_text = "Модель вернула пустой ответ (нет содержимого)."
                    logger.warning("ARM single-run: model %s returned empty response", model["key"])
                friendly_text, detailed_text = humanize_model_error(cleaned_text, include_detail=True)
                short_response = friendly_text[:300] + ("..." if len(friendly_text) > 300 else "")
                is_ok = bool(friendly_text) and "ошибка" not in friendly_text.lower()[:25]
                status = "ok" if is_ok else "error"
                duration = round(perf_counter() - started, 2)
                result_item = {
                    "model_key": model["key"],
                    "model_title": model["title"],
                    "duration": duration,
                    "tokens": tokens,
                    "tokens_prompt": prompt_tokens,
                    "tokens_cached": _extract_cached_prompt_tokens(response),
                    "short_response": short_response,
                    "status": status,
                    "raw_response": detailed_text,
                    "truncated": bool(single_truncated),
                }
            except Exception as exc:
                exc_text = str(exc)
                friendly_text, detailed_text = humanize_model_error(exc_text, include_detail=True)
                duration = round(perf_counter() - started, 2)
                status = "error"
                result_item = {
                    "model_key": model["key"],
                    "model_title": model["title"],
                    "duration": duration,
                    "tokens": 0,
                    "tokens_prompt": 0,
                    "tokens_cached": 0,
                    "short_response": friendly_text or f"Ошибка вызова модели: {exc_text}",
                    "status": status,
                    "raw_response": detailed_text,
                    "truncated": False,
                }

            # Persist the per-model result row (source of truth for reports).
            AIModelTestResult.objects.update_or_create(
                run=test_run,
                model_key=model["key"],
                defaults={
                    "model_title": model["title"],
                    "status": status,
                    "duration_seconds": duration,
                    "tokens": result_item["tokens"],
                    "short_response": result_item["short_response"],
                    "raw_response": (result_item["raw_response"] or "")[:8000],
                    "truncated": bool(result_item.get("truncated")),
                    "updated_at": timezone.now(),
                },
            )

            with _jobs_lock:
                job = _jobs.get(run_id)
                evicted = job is None
                if not evicted:
                    job.setdefault("results", []).append(result_item)
                    job["completed_models"] = index
                    if index < total:
                        next_model = ordered_models[index]
                        job["current_model_key"] = next_model["key"]
                        job["current_model_title"] = next_model["title"]
                    else:
                        job["current_model_key"] = ""
                        job["current_model_title"] = ""
                    job["updated_at_ts"] = time.time()

            if evicted:
                # In-memory job evicted mid-run; mark the persisted run terminal
                # so the DB (source of truth) is not orphaned. DB writes are done
                # outside the lock to avoid holding _jobs_lock across DB round-trips
                # (it is shared with the polling get_arm_run_snapshot).
                end_time = timezone.now()
                AIModelTestRun.objects.filter(pk=test_run.pk).update(
                    status=AIModelTestRun.STATUS_FAILED,
                    finished_at=end_time,
                    error_message="ARM job evicted while running",
                )
                if log is not None:
                    AIRequestLog.objects.filter(pk=log.pk).update(
                        received_at=end_time,
                        status=AIRequestLog.STATUS_ERROR,
                        error_message="ARM job evicted while running",
                    )
                return

        with _jobs_lock:
            job = _jobs.get(run_id)
            evicted = job is None
            if not evicted:
                job["report"] = _build_report(job.get("results") or [])
                job["status"] = "completed"
                job["updated_at_ts"] = time.time()
                results = list(job.get("results") or [])
                report = job["report"]
        # NOTE: results/report captured under the lock; DB writes use them below.

        if evicted:
            # Job evicted after the last model but before the final update:
            # per-model rows are already in the DB. Rebuild the report from the
            # DB and persist COMPLETED so the run is not orphaned in RUNNING.
            # Done outside the lock to avoid holding _jobs_lock across DB reads
            # (test_run.results.all()) and writes.
            end_time = timezone.now()
            db_results = [
                {
                    "model_key": r.model_key,
                    "model_title": r.model_title,
                    "duration": r.duration_seconds or 0.0,
                    "tokens": r.tokens or 0,
                    "short_response": r.short_response,
                    "status": r.status,
                    "raw_response": r.raw_response,
                }
                for r in test_run.results.all()
            ]
            db_report = _build_report(db_results)
            if log is not None:
                any_ok = any(r.get("status") == "ok" for r in db_results)
                AIRequestLog.objects.filter(pk=log.pk).update(
                    received_at=end_time,
                    duration_seconds=(end_time - start_time).total_seconds(),
                    status=AIRequestLog.STATUS_SUCCESS if any_ok else AIRequestLog.STATUS_ERROR,
                    error_message="" if any_ok else "Все модели вернули пустой ответ",
                )
            AIModelTestRun.objects.filter(pk=test_run.pk).update(
                status=AIModelTestRun.STATUS_COMPLETED,
                finished_at=end_time,
                report=db_report or {},
            )
            return

        end_time = timezone.now()
        response_summary = json.dumps(
            [
                {
                    "model": r.get("model_title"),
                    "status": r.get("status"),
                    "duration": r.get("duration"),
                    "tokens": r.get("tokens"),
                }
                for r in results
            ],
            ensure_ascii=False,
        )
        AIRequestLog.objects.filter(pk=log.pk).update(
            received_at=end_time,
            duration_seconds=(end_time - start_time).total_seconds(),
            response_text=response_summary[:5000],
            status=AIRequestLog.STATUS_SUCCESS if any(r.get("status") == "ok" for r in results) else AIRequestLog.STATUS_ERROR,
            # Расход одиночного ARM-прогона — в журнал (иначе он не виден
            # на странице «Контроль токенов»: batch-записи токены пишут,
            # одиночные — нет). Сумма по парам прогона.
            tokens=sum(_to_int(r.get("tokens")) for r in results),
            tokens_prompt=sum(_to_int(r.get("tokens_prompt")) for r in results),
        )
        AIModelTestRun.objects.filter(pk=test_run.pk).update(
            status=AIModelTestRun.STATUS_COMPLETED,
            finished_at=end_time,
            report=report or {},
        )

    except Exception as exc:
        _update_job(
            run_id,
            status="failed",
            error_message=f"ARM процесс завершился с ошибкой: {exc}",
            current_model_key="",
            current_model_title="",
        )
        end_time = timezone.now()
        if log is not None:
            AIRequestLog.objects.filter(pk=log.pk).update(
                received_at=end_time,
                duration_seconds=(end_time - start_time).total_seconds(),
                status=AIRequestLog.STATUS_ERROR,
                error_message=str(exc)[:2000],
            )
        if test_run is not None:
            AIModelTestRun.objects.filter(pk=test_run.pk).update(
                status=AIModelTestRun.STATUS_FAILED,
                finished_at=end_time,
                error_message=str(exc)[:2000],
            )


def start_arm_sequential_run(
    message,
    selected_model_keys,
    user_id,
    *,
    programming_language_id=None,
    programming_language_name="",
    topic_id=None,
    topic_name="",
    prompt_id=None,
    prompt_name="",
    run_params=None,
):
    """Запускает single-run ARM в фоновом потоке.

    ``run_params`` — снимок полей формы запуска (models, interface_language,
    programming_language, topic, prompt, task_text, code_text) — сохраняется в
    AIModelTestRun.run_params для восстановления формы при возврате (?run_id=).
    Возвращает (run_id, error_message). Если error_message непустой — run_id=None.
    """
    handlers = get_runtime_model_handlers()
    valid_model_keys = [key for key in selected_model_keys if key in handlers]
    if not valid_model_keys:
        return None, "Выберите хотя бы одну доступную модель"

    run_id = uuid.uuid4().hex
    now_ts = time.time()
    job = {
        "run_id": run_id,
        "user_id": user_id,
        "status": "running",
        "error_message": "",
        "total_models": len(valid_model_keys),
        "completed_models": 0,
        "current_model_key": valid_model_keys[0],
        "current_model_title": handlers[valid_model_keys[0]]["title"],
        "results": [],
        "report": None,
        "run_params": run_params or {},
        "created_at_ts": now_ts,
        "updated_at_ts": now_ts,
    }

    with _jobs_lock:
        _prune_old_jobs(now_ts)
        _jobs[run_id] = job

    worker = threading.Thread(
        target=_run_job_worker,
        args=(run_id, message, valid_model_keys, user_id),
        kwargs={
            "programming_language_id": programming_language_id,
            "programming_language_name": programming_language_name,
            "topic_id": topic_id,
            "topic_name": topic_name,
            "prompt_id": prompt_id,
            "prompt_name": prompt_name,
            "run_params": run_params or {},
        },
        name=f"arm-sequential-run-{run_id[:8]}",
        daemon=True,
    )
    worker.start()

    return run_id, ""


# Оградки парсит services/code_carver.py (единственный владелец);
# алиасы сохранены для читаемости конвейера извлечения.
_CODE_FENCE_RE = FENCED_BLOCK_RE
_UNCLOSED_FENCE_RE = UNCLOSED_FENCE_RE


# Функциональные слова EN/RU. Если их доля в тексте высока — это связная проза
# (цепочка рассуждений модели), а не код. Ключевые слова Pascal/ассемблера
def _carve_code_block(cleaned, ext=""):
    """Вырезать самый длинный непрерывный фрагмент кода из текста без оградок.

    Ответ вида «проза-вступление… \n код \n проза-заключение» целиком заваливает
    `_looks_like_code` (доля кодовых строк мала), поэтому ищем прогоны код-подобных
    строк (_line_is_code), допуская ≤2 подряд некодовых строк внутри (пустые
    строки, комментарии языка). Берём самое длинное окно и валидируем его
    существующими проверками: ≥2 кодовых строк, `_looks_like_code`, не проза.

    Комментарии/строки (в т. ч. многострочные `/* … */`, докстринги, `{ … }`)
    не считаются код-строками-анкерами, но и НЕ рвут прогон: зазор считается
    только по строкам вне спанов, а окно расширяется на соседние строки
    спана. Иначе длинный комментарий в начале программы сдвигал бы старт
    окна, и `#include`/заголовок модуля терялись.
    """
    lines = [line for line in cleaned.splitlines() if line.strip()]
    ext = (ext or "").strip().lower()
    if ext:
        scan = _scan_comment_spans(lines, ext)
        judged = scan.blanked
        span_lines = scan.span_lines
    else:
        judged = lines
        span_lines = set()

    code_idx = [
        i for i, line in enumerate(judged)
        if i not in span_lines and _line_is_code(line, ext)
    ]
    if len(code_idx) < 2:
        return ""

    def _gap(a, b):
        # Некодовые строки МЕЖДУ a и b; строки спанов прозрачны.
        return sum(1 for i in range(a + 1, b) if i not in span_lines)

    # Разбиваем индексы кодовых строк на прогоны с «зазором» ≤2 некодовых строк.
    runs = []
    run = [code_idx[0]]
    for prev, cur in zip(code_idx, code_idx[1:]):
        if _gap(prev, cur) <= 2:
            run.append(cur)
        else:
            runs.append((run[0], run[-1]))
            run = [cur]
    runs.append((run[0], run[-1]))

    # Самый длинный прогон — кандидат на код (по числу строк, потом по длине).
    start, end = max(runs, key=lambda se: (se[1] - se[0] + 1))
    # Расширяем окно на смежные строки комментариев/строк: заголовок файла
    # (`/* … */`, docstring) и хвостовой закрыватель — часть кода.
    first, last = start, end
    while first - 1 >= 0 and (first - 1) in span_lines:
        first -= 1
    while last + 1 < len(lines) and (last + 1) in span_lines:
        last += 1
    window_lines = _trim_prose_tail(lines[first:last + 1], ext)
    window = "\n".join(window_lines).strip()
    kept = len(window_lines)
    code_lines = sum(
        1 for i in range(first, first + kept)
        if i not in span_lines and _line_is_code(judged[i], ext)
    )
    if code_lines < 2 or not window:
        return ""
    if _looks_like_prose(window, ext):
        return ""
    return window if _looks_like_code(window, ext) else ""


def _extract_code_from_response(text, file_extension=""):
    """Extract pure code from an AI response (gated). См. _extract_code_pipeline.

    После конвейера — гейт мусора: для языков курса (.i86/.asm/.mpc) код без
    ни одного структурного маркера (window.HYDRATION-JSON, «[ВСТАВЬТЕ ВАШ
    КОД]», протекшие рассуждения) возвращает "" — в DL такой текст не ходит
    и в code не пишется (реальные кейсы res#194/206/180).

    Конвейер вызывается ДВАЖДЫ: сначала на срезе «Альтернатива:/Вариант 2:»
    (второе решение не должно затирать основное), а при полностью пустом
    результате — на СЫРОМ тексте: раннее упоминание «Альтернатива:» в CoT
    не должно срезать ФИНАЛЬНУЮ программу, записанную ниже.
    """
    from ai.services.code_carver import has_language_marker, strip_prose_heading_lines
    code = _extract_code_pipeline(text, file_extension, apply_alt_cut=True)
    if not code and text:
        code = _extract_code_pipeline(text, file_extension, apply_alt_cut=False)
    # Финальная зачистка подписей модели — для ВСЕХ тиров и расширений:
    # фенс/незакрытый фенс/карвинг/whole-text тоже не должны протаскивать
    # «Код:»/«**Решение**:» в файл решения.
    if code:
        code = strip_prose_heading_lines(code, file_extension or "").strip()
    if code and not has_language_marker(code, file_extension or ""):
        return ""
    return code


def _extract_code_pipeline(text, file_extension, apply_alt_cut=True):
    """Extract pure code from an AI response.

    ГЛАВНЫЙ тир — ```-оградки (контракт ответа, см. _OUTPUT_FENCE_INSTRUCTION):
    ответом считается ПОСЛЕДНИЙ валидный закрытый блок (модель пишет черновики
    в оградах прямо в CoT — первый/самый длинный блок почти всегда черновик,
    кейсы #2606800/#2606786/#2606762). Внутри блока проза не «бракует»
    кандидата, а вырезается (code_carver.sanitize_fenced_block), после чего
    блок уходит в DL КАК ЕСТЬ: структурник языка работает только валидатором
    («это программа»), границы блока он не переопределяет — иначе его
    эвристики конца (`jmp ends` в теле, `ends:` без цикла) обрезали идеальный
    фенс (живые прогоны i8086, 2026-10-29).

    Если последняя оградка НЕ закрыта (ответ оборван внутри фенса), закрытые
    блоки — черновики: берём только хвост незакрытой оградки; не вышло — пусто
    (воркер сделает авто-ретрай «сразу код»), черновик в DL не уходит.

    Остальные тиры (фолбэки для ответов БЕЗ оградок и для «финал без фенса»):
    структурник по всему тексту → незакрытая оградка → карвинг прогона
    код-строк → relaxed-структурник (простыня CoT, #2606801) → whole-text.
    Утечка оградок срезается strip_code_fence_lines().

    apply_alt_cut=False отключает срез «Альтернатива:/Вариант 2:»
    (спасательный прогон _extract_code_from_response).

    Если кода в ответе нет вовсе, возвращается пустая строка (воркер
    засчитает «код не извлечён»), а не простыня рассуждений.
    """
    if not text:
        return ""
    cleaned = _strip_think_blocks(text).strip()
    ext = (file_extension or "").strip().lower()

    from ai.services import code_carver
    # «Альтернатива:/Вариант 2:…» с кодом второго решения срезаются ДО всех
    # экстракторов (структурники, фенсы и карвинг работают по одному тексту).
    if apply_alt_cut:
        cleaned = code_carver.cut_after_alternative_heading(cleaned)
    structural = None
    if ext in (".i86", ".asm"):
        structural = code_carver.extract_asm_i86
    elif ext == ".mpc":
        structural = code_carver.extract_mpa_c
    elif not ext:
        if code_carver.has_asm_markers(cleaned):
            structural = code_carver.extract_asm_i86
        elif code_carver.has_mpa_markers(cleaned):
            structural = code_carver.extract_mpa_c

    def _accept_fence(block):
        """Код из содержимого оградки (уже без прозы) или "".

        Оградка — контракт ответа, поэтому её содержимое уходит в DL КАК ЕСТЬ:
        структурник языка здесь только ВАЛИДАТОР («в блоке действительно
        программа»). Его результат не отдаём — иначе он режет блок по своим
        эвристикам конца (`jmp ends` в теле принимался за конец программы,
        `ends:` терял останавливающий цикл), и в DL уходил обрезанный хвост
        идеального ответа модели.
        """
        if _looks_like_prose(block, ext):
            return ""
        candidate = code_carver.sanitize_fenced_block(block, ext)
        if not candidate:
            return ""
        if structural is not None:
            if not structural(candidate):
                return ""
            return code_carver.strip_code_fence_lines(candidate)
        if _mid_prose_lines(candidate, ext):
            return ""
        return code_carver.strip_code_fence_lines(candidate) if _looks_like_code(candidate, ext) else ""

    # === Главный тир: последняя ЗАКРЫТАЯ оградка — финальный ответ ===
    closed_fences = _CODE_FENCE_RE.findall(cleaned)
    # «Финальный блок не закрыт» определяется по ТЕКСТУ ПОСЛЕ последнего
    # закрытого блока (не по чётности строк-оградок): веб-пулы склеивают
    # открывающую ``` с прозой («…Вывести только код.```asm»), такая строка
    # не начинается с ``` и ломала счёт чётности — валидный закрытый финал
    # принимался за обрыв («код не извлечён», логи GLM 5.3 Flash на
    # #2606800/#2606786/#2606762 при живом прогоне 2026-10-28).
    last_block_end = None
    for match in _CODE_FENCE_RE.finditer(cleaned):
        last_block_end = match.end()
    unclosed_after = (
        _UNCLOSED_FENCE_RE.search(cleaned[last_block_end:])
        if closed_fences and last_block_end is not None else None
    )
    if unclosed_after is not None:
        found = _accept_fence(unclosed_after.group(1))
        if found:
            return found
        # Финал не извлёкся: черновик из закрытых блоков не подменяет его —
        # пустой код включит авто-ретрай воркера.
        return ""
    if closed_fences:
        for block in reversed(closed_fences):
            found = _accept_fence(block)
            if found:
                return found
        # Ни один фенс не валиден — финал мог быть БЕЗ оградки (```-цитата
        # посреди CoT, а программа ниже); не обрываем пайплайн, идём дальше.

    # === Фолбэки: ответ мог прийти без оградок ===
    if structural is not None:
        found = structural(cleaned)
        if found:
            return found
    # Незакрытая оградка: всё после открывающей строки — код (маркер сильный,
    # бракуем только очевидную прозу и рассуждения посреди).
    unclosed = _UNCLOSED_FENCE_RE.search(cleaned)
    if unclosed:
        tail_lines = [line for line in unclosed.group(1).splitlines() if line.strip()]
        tail_lines = _trim_prose_tail(tail_lines, ext)
        candidate = "\n".join(tail_lines).strip()
        candidate = code_carver.strip_prose_heading_lines(candidate, ext).strip()
        if candidate and not _looks_like_prose(candidate, ext) and not _mid_prose_lines(candidate, ext):
            return code_carver.strip_code_fence_lines(candidate)
    # Смесь «проза + код» без оградок — карвинг самого длинного код-фрагмента.
    carved = _carve_code_block(cleaned, ext)
    if carved and not _mid_prose_lines(carved, ext):
        return code_carver.strip_code_fence_lines(carved)
    # === Аварийный relaxed-тир: «долгое рассуждение без фенсов» ===
    # Простыня CoT, внутри которой модель ПОЛНОСТЬЮ проговаривает программу
    # (реальный кейс #2606801: Web_DeepSeek(Thinking), C-МПА, ни одного
    # фенса, программы внутри прозы) — все строгие тиры выше дали пусто.
    # Структурник с relaxed=True пропускает прозя-валидации: multi-window
    # выцепляет программу по БАЛАНСНЫМ окнам скобок; наружный гейт
    # has_language_marker (_extract_code_from_response) остаётся единственным.
    if structural is not None and (ext in (".i86", ".asm", ".mpc") or not ext):
        found = structural(cleaned, relaxed=True)
        if found:
            return code_carver.strip_code_fence_lines(found)
    # Без оградок: проза-рассуждения и текст без кодовых маркеров — не код.
    if _looks_like_prose(cleaned, ext):
        return ""
    whole = code_carver.strip_code_fence_lines(cleaned)
    if _looks_like_code(whole, ext) and not _mid_prose_lines(whole, ext):
        return whole
    return ""


def _test_solution_on_dl(session_id, node_id, code, file_extension, max_polls=30, poll_interval=3.0, task_id=0, run_id=None, course_id=None, delta="", file_name="", cancel_check=None):
    """Send code to DL for real testing and poll for the result.

    Returns a dict:
        {
            "verdict": _VERDICT_SOLVED / _VERDICT_FAILED / None,
            "comment": str,        # DL comment (test result details)
            "submit_error": str,   # error message if send-solution failed
            "queue_id": int,       # DL queue id (0 if submit failed)
            "delta_id": int,       # id тестирующей машины (Дельты), 0 — не назначена
            "delta_name": str,     # имя тестирующей машины ("" — не назначена)
            "code_sent": str,      # the code that was sent to DL
            "cancelled": bool,     # True if aborted by cancel request
        }
    verdict is None if the DL test could not be performed.

    ``run_id`` (опционально) — id batch-прогона: если передан, цикл поллинга
    проверяет ``_is_cancel_requested(run_id)`` перед каждой итерацией и
    прерывается досрочно (отмена срабатывает в пределах одного ``poll_interval``
    вместо ожидания всех ``max_polls``).

    ``course_id`` (опционально) — если передан, перед send-solution вызывается
    ``ensure_course_session`` для активации курса в сессии DL (иначе send-solution
    отдаёт 400 при courseID=0 в сессии).

    ``cancel_check`` (опционально) — вызываемый без аргументов предикат
    «пора остановиться». Проверяется в цикле поллинга; используется
    лабораторией промптов (у неё свои pause/cancel-флаги, не ARM-``_jobs``).

    ``delta`` (опционально) — тестирующая машина (Дельта): ID или ТОЧНОЕ
    название (контракт DL v1.4.2). ``file_name`` (опционально) — имя
    временного файла решения (контракт DL v1.4.2, SendSolutionRequest.fileName).
    """
    from ai.integrations.dl_api_client import (
        send_solution_to_dl, get_solution_result_from_dl,
        DLServerError, DLUnauthorizedError, ensure_course_session,
    )

    result = {
        "verdict": None,
        "comment": "",
        "submit_error": "",
        "queue_id": 0,
        "delta_id": 0,
        "delta_name": "",
        "code_sent": code[:5000],
        "cancelled": False,
        # True — DL отклонил запрос (HTTP 401): сессия DLSID истекла.
        # Отдельный флаг, чтобы пара получила причину «Ошибка DL: не
        # авторизован», а не «причина не распознана».
        "unauthorized": False,
    }

    # Activate the course in the DL session before send-solution — DL requires
    # courseID != 0 in the session, otherwise send-solution returns 400.
    if course_id:
        ensure_course_session(session_id, course_id, node_id)

    # Step 1: submit code to DL.
    submit_resp = None
    try:
        submit_resp = send_solution_to_dl(
            session_id, node_id, code, file_extension,
            course_id=course_id, file_name=file_name, delta=delta,
        )
    except DLUnauthorizedError as exc:
        # DL отклонил: сессия DLSID истекла/невалидна (HTTP 401). Пробу с
        # taskId вместо nodeId НЕ делаем (отказ авторизации не про id) и
        # поллинг не запускаем — пара закрывается сразу с понятной причиной.
        result["submit_error"] = f"send-solution: {exc}"
        result["unauthorized"] = True
        return result
    except DLServerError as exc:
        msg = str(exc)
        result["submit_error"] = f"send-solution: {msg}"
        # Отказы send-solution (400/500/…) недокументированы (док описывает
        # только 401/500), DL не поясняет, какое поле отвергнуто. Контракт REST
        # API требует courseId в теле — он передаётся; ensure_course_session выше
        # дополнительно активирует курс в сессии. При любом отказе отправки
        # проверяем эмпирическую гипотезу: возможно send-solution ждёт не nodeId,
        # а taskId (get-task-info возвращает оба id). Отправляем task_id в поле
        # nodeId (courseId тот же); если принято — продолжаем поллинг.
        if task_id and task_id != node_id:
            try:
                alt_resp = send_solution_to_dl(
                    session_id, task_id, code, file_extension,
                    course_id=course_id, file_name=file_name, delta=delta,
                )
                alt_qid = alt_resp.get("queueId") or 0
                if alt_qid > 0:
                    # taskId принят — nodeId был не тем идентификатором.
                    # Чистим ошибку и идём к поллингу (verdict по реальным тестам).
                    submit_resp = alt_resp
                    result["submit_error"] = ""
                else:
                    alt_msg = alt_resp.get("message", "")
                    result["submit_error"] += (
                        f" | проба taskId={task_id} вместо nodeId: отклонён "
                        f"(queueId=0{f' ({alt_msg})' if alt_msg else ''})"
                    )
            except Exception as alt_exc:
                result["submit_error"] += f" | проба taskId={task_id} вместо nodeId: {alt_exc}"
        if not submit_resp:
            result["submit_error"] += (
                " — DL отклонил отправку решения. courseId/nodeId/"
                "fileExtension переданы по контракту REST API, язык выбран "
                "корректно. Вероятные причины: задача не принимает отправку через "
                "REST API (напр. раздел «Программы с подсказками»), у сессии нет "
                "прав на отправку для этой ноды, либо код не прошёл серверную "
                f"валидацию. Проверьте задачу вручную на dl.gsu.by "
                f"(nodeId={node_id}, taskId={task_id}, courseId={course_id})."
            )
            return result
    except Exception as exc:
        result["submit_error"] = f"send-solution: {exc}"
        return result

    queue_id = submit_resp.get("queueId")
    result["queue_id"] = queue_id or 0
    if not queue_id or queue_id <= 0:
        msg = submit_resp.get("message", "")
        result["submit_error"] = f"send-solution вернул queueId={queue_id}" + (f" ({msg})" if msg else "")
        return result

    # Step 2: poll for the result.
    for _ in range(max_polls):
        # Кооперативная отмена: проверяем флаг перед каждой итерацией поллинга,
        # иначе прерванный прогон висел бы до max_polls*poll_interval (до 90с).
        if run_id is not None and _is_cancel_requested(run_id):
            result["submit_error"] = "cancelled"
            result["cancelled"] = True
            return result
        if cancel_check is not None and cancel_check():
            result["submit_error"] = "cancelled"
            result["cancelled"] = True
            return result
        time.sleep(poll_interval)
        try:
            poll_resp = get_solution_result_from_dl(session_id, queue_id)
        except DLUnauthorizedError as exc:
            # Сессия DL истекла прямо во время опроса — дальше опрашивать
            # бессмысленно: закрываем пару сразу.
            result["submit_error"] = f"get-solution-result: {exc}"
            result["unauthorized"] = True
            return result
        except Exception as exc:
            result["submit_error"] = f"get-solution-result: {exc}"
            return result

        is_finished = poll_resp.get("isFinished")
        comment = poll_resp.get("comment", "") or ""
        # Машина (Дельта), на которой идёт/шла проверка: deltaId/deltaName
        # (docs/dl-rest-api.json, GetResultResponse). 0/"" — машина ещё не назначена.
        try:
            result["delta_id"] = int(poll_resp.get("deltaId") or 0)
        except (TypeError, ValueError):
            result["delta_id"] = 0
        result["delta_name"] = str(poll_resp.get("deltaName") or "")

        if is_finished:
            result["comment"] = comment
            result["verdict"] = _verdict_from_dl_comment(comment)
            return result

    # Timed out waiting for DL.
    result["submit_error"] = f"timeout: DL не ответил за {max_polls * poll_interval}с (queueId={queue_id})"
    return result


def _build_batch_model_progress(ordered_models, tasks, rerun_pairs):
    """Per-model прогресс прогона (job["model_progress"]); порядок = ordered_models.

    total — сколько пар у модели в этом прогоне (у перезапуска — только её
    нерешённые пары); done/current_*/status ведут model-потоки под _jobs_lock.
    """
    entries = []
    for model in ordered_models:
        if rerun_pairs is not None:
            total = sum(
                1 for task in tasks
                if model["key"] in (rerun_pairs.get(task.node_id) or ())
            )
        else:
            total = len(tasks)
        entries.append({
            "model_key": model["key"],
            "model_title": model["title"],
            "done": 0,
            "total": total,
            "current_task_node_id": "",
            "current_task_name": "",
            "status": "running",
        })
    return entries


def _acquire_dl_run_lock(dl_lock, run_id):
    """Взять run-level DL-лок, оставаясь отзывчивым к отмене.

    Фаза тестирования на DL (ensure_course_session + send-solution + полл) —
    единственный общий ресурс model-потоков прогона (одна DLSID-сессия на весь
    прогон), поэтому сериализуется локом. Ожидание чужого DL-теста может
    длиться до max_polls*poll_interval (до 90с) — крутим acquire с таймаутом,
    между попытками проверяя cancel_requested. True — лок ВЗЯТ (обязательно
    вызвать dl_lock.release()); False — отмена/нет прогона, лок не взят.
    """
    while True:
        if dl_lock.acquire(timeout=1.0):
            if _is_cancel_requested(run_id):
                dl_lock.release()
                return False
            return True
        if _is_cancel_requested(run_id):
            return False


def _prepare_batch_run(
    state, run_id, node_ids, ordered_models, user_id, session_id, *,
    ui_language, dl_test, prompt_id, course_id, solve_file_extension,
    solve_prog_lang_name, programming_language_id, programming_language_name,
    prompt_name, topic_id, topic_name, run_params, rerun, rerun_pairs,
    start_time, run_name="", save_solutions=False, delta="", file_name="",
    run_type=AIModelTestRun.RUN_TYPE_BATCH, prompt_attempts=0,
    use_solution_examples=True,
):
    """Однопоточная подготовка batch-прогона (фаза воркера до model-потоков).

    Создаёт/переиспользует AIModelTestRun + AIRequestLog, резолвит задачи
    (ensure_task) и вычисляет per-task контекст (расширение/язык/тема/
    промпт) — model-потоки получают готовые данные и не мутируют общих
    кэшей. ``state`` — изменяемый dict, куда test_run/log кладутся сразу после
    создания: если подготовка упадёт дальше, внешний обработчик воркера всё
    ещё сможет пометить их FAILED. Возвращает ctx для model-потоков; None —
    писать нечего (guard «нет задач/моделей»: failed-записи сделаны здесь же,
    воркер просто завершается).
    """
    from ai.services.task_registry import (
        EXTENSION_TO_LANG,
        dl_tree_path_map,
        ensure_task,
    )

    user, username, external_id, full_name = _resolve_user(user_id)
    models_titles = [m["title"] for m in ordered_models]
    run_name = run_name or (run_params or {}).get("run_name", "")

    if rerun:
        # Перезапуск нерешённых пар: прогон уже есть в БД — переиспользуем
        # его строку (результаты вольются update_or_create'ом в тот же run);
        # отсчёт «Прогон» на фронте — от исходного started_at.
        rerun_pairs_count = sum(len(keys) for keys in (rerun_pairs or {}).values())
        AIModelTestRun.objects.filter(run_id=run_id).update(
            status=AIModelTestRun.STATUS_RUNNING,
            finished_at=None,
            error_message="",
            message=f"Batch solve rerun {run_id}: {rerun_pairs_count} нерешённых пар",
        )
        test_run = AIModelTestRun.objects.get(run_id=run_id)
    else:
        is_prompt_debug = run_type == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG
        run_message = (
            f"Prompt debug: {len(node_ids)} задач × {len(ordered_models)} моделей, "
            f"попыток на пару: {prompt_attempts}"
            if is_prompt_debug
            else f"Batch solve: {len(node_ids)} задач × {len(ordered_models)} моделей"
        )
        run_values = {
            "run_type": run_type,
            "user": user,
            "status": AIModelTestRun.STATUS_RUNNING,
            "started_at": start_time,
            "finished_at": None,
            "message": run_message,
            "error_message": "",
            "total_models": len(ordered_models),
            "programming_language_id": programming_language_id,
            "programming_language_name": programming_language_name or "",
            "topic_id": topic_id,
            "topic_name": topic_name or "",
            "prompt_id": prompt_id,
            "prompt_name": prompt_name or "",
            "course_id": course_id or None,
            "run_params": run_params or {},
            "run_name": (run_name or "")[:255],
            "heartbeat_at": timezone.now(),
            "progress_total": len(node_ids) * len(ordered_models),
        }
        test_run = AIModelTestRun.objects.filter(run_id=run_id).first()
        if test_run is None:
            test_run = AIModelTestRun.objects.create(run_id=run_id, **run_values)
        else:
            # Run уже создан web-процессом перед постановкой в очередь.
            AIModelTestRun.objects.filter(pk=test_run.pk).update(**run_values)
            test_run.refresh_from_db()
    state["test_run"] = test_run
    if run_type == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG:
        log_mode = AIRequestLog.MODE_PROMPT_DEBUG
        log_message = f"Prompt debug run {run_id}"
    else:
        log_mode = AIRequestLog.MODE_BATCH_SOLVE
        log_message = f"Batch solve rerun {run_id}" if rerun else f"Batch solve run {run_id}"
    log = AIRequestLog.objects.create(
        user=user,
        username=username,
        external_user_id=external_id,
        user_full_name=full_name,
        source=AIRequestLog.SOURCE_ARM,
        mode=log_mode,
        sent_at=start_time,
        model_names=models_titles,
        message=log_message,
        # Индексированный признак batch-записи: заменяет парсинг
        # «Batch solve run <hex>» из текста message (полный scan по журналу
        # на каждой загрузке «Настройки ИИ-приложения»).
        batch_run_id=run_id,
        programming_language_id=programming_language_id,
        programming_language_name=programming_language_name or "",
        topic_id=topic_id,
        topic_name=topic_name or "",
        prompt_id=prompt_id,
        prompt_name=prompt_name or "",
    )
    state["log"] = log

    # Resolve node_ids → Task objects via DL get-task-info + ensure_task.
    # Язык формы прогона прокидывается в ensure_task: задача получает язык
    # текущего прогона, а тема чужого языка перегадывается из path с
    # фильтром по этому языку — иначе _resolve_batch_prompt резолвит
    # (новый язык, stale-тема старого) и не находит точную привязку.
    tasks = []
    # Пути в дереве DL — из кэша дерева курса (без запросов к DL): нужны для
    # честной подписи темы в отчёте (папка DL, а не имя задачи).
    path_map = dl_tree_path_map(course_id) if course_id else {}
    for node_id in node_ids:
        task = ensure_task(
            node_id, session_id=session_id, course_id=course_id,
            programming_language_id=programming_language_id,
            # Тема прогона (выбрана оператором на форме) — запасной вариант,
            # если тему задачи не удалось определить из ветки DL: без неё в
            # отчёте появлялись строки «Без темы» вместо задействованных тем.
            fallback_topic_id=topic_id,
        )
        if task is None:
            continue
        if not task.tree_path:
            path = path_map.get(str(node_id))
            if path:
                task.tree_path = path[:512]
                task.save(update_fields=["tree_path"])
        tasks.append(task)

    # Refetch со select_related: model-потоки читают task.topic.* /
    # task.programming_language.* в теле пары — ленивая загрузка FK дала бы
    # лишний запрос на каждую пару и работала на чужом соединении.
    fetched = Task.objects.filter(
        pk__in=[t.pk for t in tasks]
    ).select_related("topic", "programming_language").in_bulk()
    tasks = [fetched[t.pk] for t in tasks if t.pk in fetched]

    # Перезапуск: у каждой задачи — СВОЙ набор моделей (только нерешённые
    # пары), поэтому объём считается попарно, а не tasks × models.
    total_pairs = len(tasks) * len(ordered_models)
    if rerun_pairs is not None:
        total_pairs = sum(
            1 for task in tasks for model in ordered_models
            if model["key"] in (rerun_pairs.get(task.node_id) or ())
        )
    _update_job(
        run_id,
        total_pairs=total_pairs,
        completed_pairs=0,
        model_progress=_build_batch_model_progress(ordered_models, tasks, rerun_pairs),
        current_task_node_id=tasks[0].node_id if tasks else "",
        current_task_name=tasks[0].name if tasks else "",
        current_model_key=ordered_models[0]["key"] if ordered_models else "",
        current_model_title=ordered_models[0]["title"] if ordered_models else "",
    )

    if not tasks or not ordered_models:
        _update_job(run_id, status="failed", error_message="Нет задач или моделей для запуска.")
        end_time = timezone.now()
        AIModelTestRun.objects.filter(pk=test_run.pk).update(
            status=AIModelTestRun.STATUS_FAILED, finished_at=end_time,
            error_message="Нет задач или моделей для запуска",
        )
        AIRequestLog.objects.filter(pk=log.pk).update(
            received_at=end_time, status=AIRequestLog.STATUS_ERROR,
            error_message="Нет задач или моделей для запуска",
        )
        return None

    # Промпты по привязке резолвятся per-task; кэш по (язык, тема) —
    # задачи одной темы не дёргают БД повторно. Строится ЗДЕСЬ (однопоточно),
    # дальше model-потоки его только читают.
    prompt_cache: dict = {}
    task_ctxs = []
    for task in tasks:
        topic_name = task.topic.topic_name_ru if task.topic else ""
        # Расширение для DL-тестирования: ручной выбор пользователя имеет
        # приоритет над авто-определением задачи (тема из дерева DL не задаёт
        # язык однозначно — курс "[Ассемблер i8086, C-MPA]" содержит оба).
        effective_ext = (solve_file_extension or task.file_extension or "").strip()
        prog_lang_name = solve_prog_lang_name or (
            task.programming_language.language_name if task.programming_language else ""
        )
        # Fallback: derive language name from effective file_extension for
        # DL tree tasks that have no programming_language set.
        # EXTENSION_TO_LANG — канонический map из task_registry (DRY).
        if not prog_lang_name and effective_ext:
            prog_lang_name = EXTENSION_TO_LANG.get(effective_ext, "")

        # Промпт на задачу: явный выбор пользователя приоритетен; иначе
        # привязка ArmPromptBinding по теме задачи (тема определяется из
        # ветки DL через ensure_task → Task.topic).
        task_prompt_id = prompt_id
        if task_prompt_id is None:
            task_prompt_id = _resolve_batch_prompt(
                task, programming_language_id, prompt_cache,
            )
        task_ctxs.append({
            "task": task,
            "node_id": task.node_id,
            "task_name": task.name,
            "effective_ext": effective_ext,
            "prog_lang_name": prog_lang_name,
            "topic_name": topic_name,
            "topic_id": task.topic_id,
            "prompt_id": task_prompt_id,
            # Путь задачи в дереве DL — подпись темы, когда локальная тема
            # не определена (папка DL вместо имени задачи).
            "tree_path": task.tree_path or "",
        })

    # ── Снимок сообщений и кэш-порядок ────────────────────────────────────
    # Промпт фиксируется на старте прогона: одна сборка сообщения на задачу
    # вместо сборки на каждую пару (N×M) и защита от правок промпта во время
    # прогона. «Отладка промтов» исключена: её основной проход передаёт
    # override, а проверочный цикл обязан перечитывать промпт из БД уже с
    # закоммиченными правками (иначе проверка шла бы по старому тексту).
    batch_snapshot = run_type == AIModelTestRun.RUN_TYPE_BATCH
    prompt_ids = set()
    for tc in task_ctxs:
        try:
            tc["prompt_id"] = int(tc["prompt_id"]) if tc["prompt_id"] else None
        except (TypeError, ValueError):
            tc["prompt_id"] = None
        if tc["prompt_id"]:
            prompt_ids.add(tc["prompt_id"])
    prompts_by_id: dict = {}
    if prompt_ids:
        from ai.models import Prompt

        prompts_by_id = Prompt.objects.select_related("shared_prompt").in_bulk(
            prompt_ids
        )

    def _prompt_obj(tc):
        return prompts_by_id.get(tc["prompt_id"]) if tc["prompt_id"] else None

    if batch_snapshot:
        for tc in task_ctxs:
            try:
                tc["solve_message"] = _build_solve_message(
                    tc["task"].statement, tc["prog_lang_name"], tc["topic_name"],
                    ui_language, tc["prompt_id"],
                    file_extension=tc["effective_ext"], prompt=_prompt_obj(tc),
                )
            except Exception:  # noqa: BLE001 — одна задача не должна ронять прогон
                logger.exception(
                    "ARM batch: сообщение задачи «%s» не собрано",
                    tc["task_name"],
                )
                _append_run_log(
                    run_id,
                    f"«{tc['task_name']}»: промпт не собрался — "
                    "используется базовая инструкция",
                )
                tc["solve_message"] = _build_solve_message(
                    tc["task"].statement, tc["prog_lang_name"], tc["topic_name"],
                    ui_language, file_extension=tc["effective_ext"],
                )

    # Few-shot из кэша решённых задач: один пример на тему, кэш за прогон
    # (не N запросов к TaskSolution). Код берётся из ранее принятого решения
    # ТОГО ЖЕ языка и темы; текущая задача исключается. «Отладка промтов»
    # примеров не получает — её промпт изменяется и проверяется отдельно.
    # Чекбокс оператора «учитывать решённые задачи» может отключить примеры
    # полностью — тогда модели получают только промпт и условие.
    if batch_snapshot and use_solution_examples:
        from ai.services.solution_cache import find_topic_example

        fewshot_cache: dict = {}
        for tc in task_ctxs:
            topic_key = tc["topic_id"] or (tc["topic_name"] or "").strip().lower()
            if not topic_key:
                tc["fewshot_block"] = ""
                continue
            if topic_key not in fewshot_cache:
                try:
                    fewshot_cache[topic_key] = find_topic_example(
                        programming_language_id,
                        topic_id=tc["topic_id"],
                        topic_name=tc["topic_name"],
                        exclude_node_id=tc["node_id"],
                    )
                except Exception:  # noqa: BLE001 — пример не должен ронять прогон
                    logger.exception(
                        "ARM batch: пример по теме «%s» не найден",
                        tc["topic_name"],
                    )
                    fewshot_cache[topic_key] = None
            example = fewshot_cache[topic_key]
            if example is not None and example.task_node_id == tc["node_id"]:
                # Кэш темы мог отдать решение ЭТОЙ задачи (первый запрос по
                # теме делался с другим exclude) — себе пример не подсовываем.
                tc["fewshot_block"] = ""
            else:
                tc["fewshot_block"] = _build_fewshot_block(example, ui_language)

    # Кэш имён промптов для записи в «Решённые задачи» (save_solutions) и
    # диагностики: из уже загруженных объектов, без запроса на каждый pk.
    prompt_name_cache: dict = {
        pid: (obj.prompt_name_ru or "") for pid, obj in prompts_by_id.items()
    }
    for tc in task_ctxs:
        pid = tc["prompt_id"]
        if pid and pid not in prompt_name_cache:
            prompt_name_cache[pid] = _prompt_display_name(pid)

    # Точная группировка по общему префиксу: провайдер кэширует только
    # префикс, поэтому задачи одной группы должны идти подряд — иначе тёплый
    # кэш темы вытесняется задачами других тем. Только batch: у «Отладки
    # промтов» порядок попыток и проверки задаётся своей логикой.
    execution_ctxs = task_ctxs
    if batch_snapshot:
        prefix_to_group: dict = {}
        cache_groups: dict = {}
        for tc in task_ctxs:
            prefix = _solve_cache_prefix(
                tc["prog_lang_name"], tc["topic_name"], ui_language,
                tc["prompt_id"], tc["effective_ext"], prompt=_prompt_obj(tc),
            )
            gid = prefix_to_group.get(prefix)
            if gid is None:
                gid = len(prefix_to_group)
                prefix_to_group[prefix] = gid
                cache_groups[gid] = {
                    "count": 0,
                    "prefix_len": len(prefix),
                    "message_chars": 0,
                    "prompt_name": prompt_name_cache.get(tc["prompt_id"]) or "",
                }
            tc["cache_group"] = gid
            group = cache_groups[gid]
            group["count"] += 1
            group["message_chars"] += len(tc.get("solve_message") or "") or (
                len(prefix) + len(tc["task"].statement or "")
            )

        # Порядок выполнения: стабильная сортировка по группе (внутри группы —
        # исходный порядок). task_ctxs не мутируем: отображение, прогресс и
        # отчёт остаются в прежнем порядке.
        execution_ctxs = sorted(task_ctxs, key=lambda tc: tc.get("cache_group", 0))
        _log_batch_cache_groups(run_id, cache_groups)

    return {
        "run_id": run_id,
        "session_id": session_id,
        "user_id": user_id,
        "user": user,
        "external_id": external_id,
        "course_id": course_id,
        "ui_language": ui_language,
        "dl_test": dl_test,
        "save_solutions": bool(save_solutions),
        # Учитывать ли решённые задачи/опыт прогона в промпте пары: False —
        # каждая модель получает только промпт и условие задачи.
        "use_solution_examples": bool(use_solution_examples),
        "delta": delta or "",
        "file_name": file_name or "",
        "programming_language_id": programming_language_id,
        "test_run": test_run,
        "log": log,
        "task_ctxs": task_ctxs,
        # Порядок обхода задач моделью: подряд по общему префиксу промпта
        # (кэш провайдера). Остальные потребители читают task_ctxs.
        "execution_ctxs": execution_ctxs,
        "prompt_name_cache": prompt_name_cache,
        "rerun_pairs": rerun_pairs,
        "start_time": start_time,
        "run_type": run_type,
        "prompt_attempts": int(prompt_attempts or 0),
        # «Отладка промтов»: payload пар (по (model_key, node_id)) для
        # проверочного прохода и счётчиков отчёта; пары с чужими/отсутствующими
        # промптами — в skipped (в проверке не участвуют).
        "prompt_debug_payloads": {},
        "prompt_debug_skipped": set(),
    }


def _run_batch_job_worker(
    run_id,
    node_ids,
    ordered_models,
    user_id,
    session_id,
    *,
    ui_language="Русский",
    dl_test=True,
    prompt_id=None,
    course_id=None,
    solve_file_extension="",
    solve_prog_lang_name="",
    programming_language_id=None,
    programming_language_name="",
    prompt_name="",
    topic_id=None,
    topic_name="",
    run_params=None,
    record_stats=False,
    run_name="",
    save_solutions=False,
    delta="",
    file_name="",
    rerun=False,
    rerun_pairs=None,
    run_type=AIModelTestRun.RUN_TYPE_BATCH,
    prompt_attempts=0,
    use_solution_examples=True,
):
    """Daemon worker for a batch-solve run.

    Takes DL node_ids (NOT DB task IDs). For each node_id, fetches task info
    from DL (get-task-info) and creates/updates a Task in DB via ensure_task.

    Модели решают ПАРАЛЛЕЛЬНО и независимо: каждая выбранная модель получает
    собственный поток со СВОЕЙ очередью задач («решил → сразу следующая»),
    модели друг друга не ожидают; при единственной модели её цикл выполняется
    inline в потоке воркера. Единственный общий ресурс прогона — DLSID-сессия
    DL: фаза тестирования (send-solution + полл + запись решения в кэш)
    сериализуется run-level локом, генерация кода у моделей перекрывается.
    Вердикт ставится строго по DL-тесту (send-solution / get-solution-result).
    ``run_params`` — снимок формы запуска (см. AIModelTestRun.run_params).
    ``record_stats`` — по завершении инкрементировать глобальную статистику
    моделей (AIModelStats), из которой питается селектор моделей чата.
    ``save_solutions`` — по каждой паре, прошедшей DL-тест (verdict solved),
    сохранять решение в кэш «Решённых задач» (TaskSolution) по правилам
    ``solution_cache.record_batch_solution``: уже решённые (на этом языке) не
    трогаются, сбой кэша не влияет на прогон.
    ``rerun`` (+ ``rerun_pairs``) — попарный перезапуск нерешённых пар:
    строки прогона переиспользуются (update_or_create в тот же run), отсчёт
    времени — от исходного started_at, отчёт в конце строится из всех строк
    прогона (job["results"] содержит только пары перезапуска). См.
    start_batch_rerun_pairs.
    """
    start_time = timezone.now()
    state = {}
    try:
        if _is_cancel_requested(run_id):
            AIModelTestRun.objects.filter(run_id=run_id).update(
                status=AIModelTestRun.STATUS_CANCELLED,
                finished_at=timezone.now(),
                error_message="Прервано пользователем",
            )
            return
        ctx = _prepare_batch_run(
            state, run_id, node_ids, ordered_models, user_id, session_id,
            ui_language=ui_language, dl_test=dl_test, prompt_id=prompt_id,
            course_id=course_id, solve_file_extension=solve_file_extension,
            solve_prog_lang_name=solve_prog_lang_name,
            programming_language_id=programming_language_id,
            programming_language_name=programming_language_name,
            prompt_name=prompt_name, topic_id=topic_id, topic_name=topic_name,
            run_params=run_params, rerun=rerun, rerun_pairs=rerun_pairs,
            start_time=start_time, run_name=run_name,
            save_solutions=save_solutions, delta=delta, file_name=file_name,
            run_type=run_type, prompt_attempts=prompt_attempts,
            use_solution_examples=use_solution_examples,
        )
        if ctx is None:
            return

        dl_lock = threading.Lock()
        if len(ordered_models) == 1:
            # Одиночная модель — цикл inline в потоке воркера: существующие
            # тесты вызывают воркер синхронно в тестовом потоке, тело пары
            # остаётся на коннекции вызывающего потока (TestCase-транзакция).
            _run_batch_model_loop(ctx, ordered_models[0], 0, dl_lock)
        else:
            threads = [
                threading.Thread(
                    target=_run_batch_model_loop,
                    args=(ctx, model, model_index, dl_lock),
                    name=f"arm-batch-{run_id[:8]}-{model['key']}",
                    daemon=True,
                )
                for model_index, model in enumerate(ordered_models)
            ]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()

        # «Отладка промтов»: после основного прохода — проверка всех пар по
        # итоговым промптам (владелец решения: пользователь). Отменённый прогон
        # проверку не запускает.
        if (
            ctx.get("run_type") == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG
            and not _is_cancel_requested(run_id)
        ):
            _run_prompt_debug_verification(ctx, ordered_models, dl_lock)

        _finalize_batch_run(ctx, record_stats=record_stats, rerun=rerun, rerun_pairs=rerun_pairs)
    except Exception as exc:
        _update_job(
            run_id, status="failed",
            error_message=f"Batch solve завершился с ошибкой: {exc}",
        )
        end_time = timezone.now()
        log = state.get("log")
        test_run = state.get("test_run")
        if log is not None:
            AIRequestLog.objects.filter(pk=log.pk).update(
                received_at=end_time,
                duration_seconds=(end_time - start_time).total_seconds(),
                status=AIRequestLog.STATUS_ERROR,
                error_message=str(exc)[:2000],
            )
        if test_run is not None:
            AIModelTestRun.objects.filter(pk=test_run.pk).update(
                status=AIModelTestRun.STATUS_FAILED,
                finished_at=end_time,
                error_message=str(exc)[:2000],
            )

def _prompt_display_name(prompt_id):
    """Имя промпта (prompt_name_ru) по pk; нет записи/пусто → ""."""
    from ai.models import Prompt

    return (
        Prompt.objects.filter(pk=prompt_id)
        .values_list("prompt_name_ru", flat=True).first() or ""
    )


def _batch_progress_entry(job, model_index):
    """Запись job["model_progress"] для модели model_index (или None)."""
    entries = job.get("model_progress") or []
    return entries[model_index] if model_index < len(entries) else None


def _append_run_log(run_id, text):
    """Дописать строку в журнал прогона (in-memory ``job["log_lines"]``).

    Лок берётся ЗДЕСЬ: ``_jobs_lock`` нереентерабельный — вызывать эту
    функцию из-под уже взятого лока нельзя (дедлок). Воркер пишет сюда
    события прогона (например, «Сбой ответа модели → повтор»), они видны
    в живом снапшоте и сохраняются в отчёте прогона.
    """
    if not run_id or not text:
        return
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return
        job.setdefault("log_lines", []).append({
            "ts": time.time(),
            "text": str(text)[:1000],
        })
        job["updated_at_ts"] = time.time()


def _batch_solve_handler(model):
    """Хендлер вызова модели в «Пакетном решении»: без think, если провайдер умеет.

    Рассуждения в пакете не нужны: Ollama стримит их в отдельное поле
    ``thinking``, и они съедают общий ``num_predict`` — ответ обрывается
    лимитом генерации ДО кода (обрезы вида «thinking не дописан, content
    пуст»). По докам Ollama (docs.ollama.com/capabilities/thinking) они
    гасятся полем ``think: false`` — «request no thinking output», весь
    бюджет остаётся ответу. У провайдеров без API-переключателя
    (web-пулы, OpenRouter) возвращается обычный хендлер: запрет
    рассуждений там уже сидит в базовом solve-сообщении
    (``_NO_RAMBLE_INSTRUCTION``).
    """
    return get_no_think_handler(model["handler"]) or model["handler"]


def _call_model_with_retries(ctx, model, message, client_id, task_label):
    """Вызов модели с автоповтором при «Сбое ответа модели».

    Возвращает ``(response, gen_seconds)`` — ответ хендлера (кортеж провайдера)
    и суммарное время вызовов модели (в попытках повторов тоже). Логика повторов:

    * вызов идёт через ``_batch_solve_handler`` — у Ollama think выключен с
      ПЕРВОГО запроса (reasoning не отнимает бюджет генерации у кода);
    * сбой (провайдер бросил исключение ИЛИ хендлер вернул is_error=True)
      печатается в журнал прогона **до** следующего вызова — сначала видно
      сбой, потом запрос уходит заново (ТЗ пользователя);
    * всего до ``_MODEL_ERROR_MAX_ATTEMPTS`` попыток;
    * успех — обычное продолжение пары.

    Если все попытки провалились И последняя упала исключением — оно
    пробрасывается наружу (общий обработчик пары запишет «Сбой ответа
    модели»). Если хендлер вернул is_error=True — возвращается последний
    ответ: вызывающий код сам разберёт его как сбой модели.
    """
    attempts = 0
    last_exc = None
    gen_seconds = 0.0
    call_handler = _batch_solve_handler(model)
    while True:
        attempts += 1
        gen_started = perf_counter()
        try:
            response = async_to_sync(call_handler)(message, client_id)
            last_exc = None
        except Exception as call_exc:  # noqa: BLE001 — сбой модели, не прогона
            response = None
            last_exc = call_exc
        gen_seconds += round(perf_counter() - gen_started, 2)
        if _is_cancel_requested(ctx["run_id"]):
            return None, gen_seconds
        if last_exc is None and not _is_model_error(response):
            return response, gen_seconds
        if last_exc is not None:
            fail_text = str(last_exc)[:200]
        else:
            fail_raw, _ = _extract_model_response(response)
            fail_text = strip_tags(_strip_think_blocks(fail_raw)).strip()[:200]
        if attempts < _MODEL_ERROR_MAX_ATTEMPTS:
            _append_run_log(
                ctx["run_id"],
                f"Сбой ответа модели ({model['title']}), задача «{task_label}»: "
                f"{fail_text or 'ошибка провайдера'} — повтор "
                f"{attempts + 1}/{_MODEL_ERROR_MAX_ATTEMPTS}",
            )
            continue
        _append_run_log(
            ctx["run_id"],
            f"Сбой ответа модели ({model['title']}), задача «{task_label}»: "
            f"{fail_text or 'ошибка провайдера'} — попыток {_MODEL_ERROR_MAX_ATTEMPTS}, "
            "пара помечена «Сбой ответа модели»",
        )
        if last_exc is not None:
            raise last_exc
        return response, gen_seconds


def _mark_batch_pair_started(run_id, model_index, model, task_ctx):
    """Пометить начало пары в прогрессе (под _jobs_lock)."""
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return
        entry = _batch_progress_entry(job, model_index)
        if entry:
            entry["current_task_node_id"] = task_ctx["node_id"]
            entry["current_task_name"] = task_ctx["task_name"]
        job["current_model_key"] = model["key"]
        job["current_model_title"] = model["title"]
        job["current_task_node_id"] = task_ctx["node_id"]
        job["current_task_name"] = task_ctx["task_name"]
        job["updated_at_ts"] = time.time()


def _mark_batch_pair_failed(run_id, model_index, exc):
    """Учесть непредвиденный сбой пары (строка в БД не записалась).

    Сам сбой не обрывает цикл модели (см. ``_run_batch_model_loop``), но прогон
    не должен отчитываться как успешный: финализация добавит примечание и
    переведёт журнал в Error.
    """
    message = str(exc)[:300] or exc.__class__.__name__
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return
        entry = _batch_progress_entry(job, model_index)
        if entry:
            entry["pair_errors"] = entry.get("pair_errors", 0) + 1
            entry["last_pair_error"] = message
        job["updated_at_ts"] = time.time()


def _mark_batch_pair_finished(run_id, model_index, item=None):
    """Записать результат пары и сдвинуть прогресс (под _jobs_lock).

    ``completed_pairs`` выводится из фактического числа ЗАВЕРШЁННЫХ результатов,
    а не из независимого счётчика: model-потоки завершают пары вперемешку,
    общий счётчик ``+= 1`` терял бы обновления (classic lost update). Отменённые
    пары результата не пишут — инвариант ``completed_pairs == len(results)``
    сохраняется и для обычного прогона, и для перезапуска.

    Upsert по ключу (модель, задача): «Отладка промтов» публикует пару ещё во
    время попыток (``_publish_live_result``, флаг ``_live``), итоговая строка
    ЗАМЕНЯЕТ её, а не задваивает (иначе счётчик завершённых пар не сходится).
    """
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return
        entry = _batch_progress_entry(job, model_index)
        if item is not None:
            results = job.setdefault("results", [])
            key = (item.get("model_key"), item.get("task_node_id"))
            for index, existing in enumerate(results):
                if (existing.get("model_key"), existing.get("task_node_id")) == key:
                    results[index] = item
                    break
            else:
                results.append(item)
            job["completed_pairs"] = sum(
                1 for row in results if not row.get("_live")
            )
            if entry:
                model_key = entry.get("model_key")
                entry["done"] = sum(
                    1 for row in results
                    if not row.get("_live") and row.get("model_key") == model_key
                )
        if entry:
            entry["current_task_node_id"] = ""
            entry["current_task_name"] = ""
        job["updated_at_ts"] = time.time()


def _mark_batch_model_finished(run_id, model_index):
    """Модель закрыла свой цикл: done/error в прогрессе + completed_models."""
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return
        entry = _batch_progress_entry(job, model_index)
        if entry:
            if entry.get("status") == "running":
                entry["status"] = "done"
            entry["current_task_node_id"] = ""
            entry["current_task_name"] = ""
        job["completed_models"] = sum(
            1 for e in (job.get("model_progress") or [])
            if e.get("status") != "running"
        )
        job["updated_at_ts"] = time.time()


def _mark_batch_model_failed(run_id, model_index):
    """Цикл модели упал с исключением: статус «error»; модель не валит прогон."""
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return
        entry = _batch_progress_entry(job, model_index)
        if entry:
            entry["status"] = "error"
        job["updated_at_ts"] = time.time()


def _pair_file_name(model, task_id, file_extension, run_file_name=""):
    """Имя файла решения, отправляемого в DL (контракт fileName).

    По умолчанию — ПОДПИСАННОЕ: ``<модель>_<task_id>.<ext>``
    («Gemma4_12345.mcp»): в DL сразу видно, чьё решение и по какой задаче.
    ``task_id`` — ID задачи DL (поле taskId из get-task-info), а не node_id
    узла дерева: именно taskId — идентификатор задачи, который видит
    пользователь в DL. Если taskId ещё не подтянут (старая запись Task),
    вызывающий передаёт node_id как fallback. Имя, заданное оператором на
    форме прогона, приоритетнее — он назвал файл сам.
    """
    if run_file_name:
        return run_file_name
    title = (model or {}).get("title") or (model or {}).get("key") or "model"
    return _build_dl_file_name(f"{title}_{task_id}", file_extension) or ""


def _process_batch_pair(ctx, task_ctx, model, dl_lock, context_block=""):
    """Тело одной пары задача×модель. Возвращает result_item; None — отмена.

    ``context_block`` — память прогона + few-shot по теме; вставляется в
    сообщение ПЕРЕД финальной инструкцией формата, поэтому контракт «ровно
    один ```-блок в конце» сохраняется, а авто-ретраи идут уже с контекстом.

    Отмена возвращает None (пара не пишется) в трёх точках: после LLM-вызова,
    в ожидании DL-лока и после поллинга DL — model-loop прекращает цикл модели
    (остальные модели не задеваются). Фаза тестирования на DL — общий ресурс
    прогона (одна DLSID-сессия) — сериализована ``dl_lock``: лок удерживается
    до записи решения в кэш «Решённых задач», сохраняя «первый решённый
    побеждает» при двух моделях на одном node_id.
    """
    task = task_ctx["task"]
    node_id = task_ctx["node_id"]
    effective_ext = task_ctx["effective_ext"]
    prog_lang_name = task_ctx["prog_lang_name"]
    topic_name = task_ctx["topic_name"]
    tree_path = task_ctx.get("tree_path") or ""
    task_prompt_id = task_ctx["prompt_id"]

    # «Время обработки» пары меряет ТОЛЬКО вызов модели (генерацию): из
    # показателя не должны вылезать чужие ожидания — DL-поллинг, ожидание
    # locа записи, очередь семафора Ollama — иначе накопленная статистика
    # моделей (AIModelStats → суффиксы «≈N сек» селектора) раздувается.
    gen_started = perf_counter()
    gen_seconds = 0.0
    verdict = _VERDICT_FAILED
    status = "error"
    short_response = ""
    raw_response = ""
    cleaned_text = ""
    tokens = 0
    prompt_tokens = 0
    cached_prompt_tokens = 0
    truncated = False
    code_only = ""
    dl_test_comment = ""
    dl_submit_error = ""
    dl_queue_id = 0
    # Номер проваленного теста (из вердикта DL) — показываем в отчёте рядом
    # с причиной, чтобы было видно, КАКОЙ именно тест упал.
    dl_test_number = 0
    # Машина (Дельта), на которой DL проверял решение (deltaId/deltaName).
    dl_delta_id = 0
    dl_delta_name = ""
    # Имя файла решения, отправленного в DL (подписанное: <модель>_<task_id>).
    pair_file_name = ""
    # Входные данные и эталонные ответы проваленных тестов (только для НЕ
    # решённых пар, которым DL разрешил выдачу теста). Список: DL отдаёт по
    # одному провалу на каждый этап проверки.
    dl_test_data = []
    # Причина провала (таксономия сбоев). Пустая строка = причина нет
    # (пара решена). Заполняется в каждой ветке ниже; последняя присваивание
    # — в ветке DL-классификации по тексту комментария.
    failure_reason = _REASON_UNDEFINED

    held_dl_lock = False
    try:
        # «Отладка промтов» подкладывает готовое сообщение с дополнениями
        # промпта (все гейты пары ниже переиспользуются как есть).
        message = task_ctx.get("solve_message_override")
        if not message:
            # Снимок batch-прогона: промпт зафиксирован на старте (одна сборка
            # на задачу вместо сборки на пару). У «Отладки промтов» снимка нет
            # намеренно — проверочный проход обязан видеть свежие правки из БД.
            message = task_ctx.get("solve_message")
        if not message:
            message = _build_solve_message(
                task.statement, prog_lang_name, topic_name, ctx["ui_language"], task_prompt_id,
                file_extension=effective_ext,
            )
        # Память прогона + few-shot по теме — до вызова модели, чтобы и
        # авто-ретраи отправлялись с тем же контекстом.
        if context_block:
            message = _inject_solve_context(
                message, context_block, ctx.get("ui_language") or "Русский",
            )
        # Вызов модели с автоповтором при «Сбое ответа модели»: сбой
        # печатается в журнал прогона, запрос пересылается СРАЗУ, попыток —
        # до _MODEL_ERROR_MAX_ATTEMPTS. Исключение провайдера — тоже сбой
        # модели: после исчерпания попыток пробрасываем его дальше (общий
        # обработчик пары запишет «Сбой ответа модели»).
        client_id = f"admin-batch-{ctx['user_id']}-{model['key']}-{ctx['run_id']}-{node_id}"
        response, gen_seconds = _call_model_with_retries(
            ctx, model, message, client_id, task.name or node_id,
        )
        # None = отмена прогона пришла во время вызова модели.
        if response is None:
            return None
        response_text, tokens = _extract_model_response(response)
        prompt_tokens = _extract_prompt_tokens(response)
        cached_prompt_tokens = _extract_cached_prompt_tokens(response)
        cleaned_text = _clean_model_text(response_text, effective_ext)
        if not cleaned_text:
            cleaned_text = "Модель вернула пустой ответ (нет содержимого)."
            logger.warning("ARM batch: model %s returned empty response for task node_id=%s", model["key"], node_id)
        friendly, detailed = humanize_model_error(cleaned_text, include_detail=True)
        # Полный вербатим ответ модели — без обрезки и без добавочного
        # DL-блока (код/DL-коммент хранятся в отдельных полях).
        raw_response = cleaned_text

        # Обрез по факту: стрим остановлен лимитом генерации — либо потолок
        # провайдера по токенам (Ollama num_predict / SambaNova max_tokens),
        # либо done_reason != "stop" из финального чанка (скрытые потолки
        # шлюза вроде «done на 2000 токенах среди фразы» — лог пары #2606829,
        # 16246: thinking не дописан, content пуст). У ошибочного вызова флага нет.
        is_model_err = _is_model_error(response)
        if not is_model_err:
            truncated = is_output_truncated(model["key"], tokens) or _response_cut_flag(response)

        # Модель вернула ошибку (таймаут/401/429/…) — кода нет, DL не
        # тестируем. Вердикт строго failed (solved — только через DL).
        if is_model_err:
            verdict = _VERDICT_FAILED
            status = "error"
            failure_reason = _REASON_MODEL_ERROR
            dl_submit_error = (friendly or cleaned_text)[:2000]
            short_response = (friendly or cleaned_text)[:300] + (
                "..." if len(friendly or cleaned_text) > 300 else ""
            )
        else:
            # Извлекаем только код модели (без markdown-оградок);
            # расширение подсказывает структурному экстрактору
            # (services/code_carver.py — вариант B).
            code_only = _extract_code_from_response(
                cleaned_text, file_extension=effective_ext or ""
            )

            # Гейт мусора: без структурного маркера языка курса
            # (HYDRATION-мусор веб-пула, «[ВСТАВЬТЕ ВАШ КОД]»,
            # протекшие рассуждения) в DL не отправляем — очередь
            # не занимаем, причина честная.
            junk_code = bool(code_only) and effective_ext in (
                ".i86", ".asm", ".mpc"
            ) and not has_language_marker(code_only, effective_ext)
            if junk_code:
                code_only = ""

            # Обрезанный ответ с ЧАСТИЧНЫМ кодом: неполная программа (.i86
            # без концевика каркаса, .mpc с несбалансированными скобками или
            # без main) не компилируется — в DL не ходим, код считается
            # «не извлечён» → ниже сработает авто-ретрай «сразу код». Для НЕ
            # обрезанных (complete) ответов гейт не применяется.
            if code_only and truncated and language_code_incomplete(code_only, effective_ext):
                code_only = ""

            # Кода НЕ извлекли (при любом исходе, не только обрезе) — один
            # авто-ретрай к ТОЙ ЖЕ модели (тот же «без think» хендлер —
            # _batch_solve_handler). Повторы недетерминированную генерацию
            # переразыгрывают; обрез — отдельная причина: ретрай ещё и с
            # припиской «сразу код» (_CUT_RETRY_INSTRUCTION). Повторный вызов
            # НЕ срывает пару: при исключении держим первый ответ; если и
            # ретрай неудачен — пара пишется как была (с truncated-флагом при
            # обрезе) и попадает в «Перезапустить нерешённые пары».
            if not code_only and not is_model_err:
                if _is_cancel_requested(ctx["run_id"]):
                    return None
                retry_started = perf_counter()
                try:
                    # Тот же хендлер, что и первый вызов: у Ollama think
                    # выключен; приписка «сразу код» — только при обрезе, у
                    # прочих причин задача идёт дословно.
                    retry_call = _batch_solve_handler(model)
                    retry_message = message
                    if truncated:
                        retry_message += "\n" + _CUT_RETRY_INSTRUCTION["en"]
                    retry_response = async_to_sync(retry_call)(
                        retry_message,
                        f"admin-batch-{ctx['user_id']}-{model['key']}-{ctx['run_id']}-{node_id}",
                    )
                    gen_seconds += round(perf_counter() - retry_started, 2)
                    if _is_cancel_requested(ctx["run_id"]):
                        return None
                    response_text, tokens = _extract_model_response(retry_response)
                    prompt_tokens = _extract_prompt_tokens(retry_response)
                    cached_prompt_tokens += _extract_cached_prompt_tokens(retry_response)
                    cleaned_text = _clean_model_text(response_text, effective_ext)
                    if not cleaned_text:
                        cleaned_text = "Модель вернула пустой ответ (нет содержимого)."
                        logger.warning(
                            "ARM batch: retry after cut returned empty response for model %s node_id=%s",
                            model["key"], node_id,
                        )
                    friendly, detailed = humanize_model_error(cleaned_text, include_detail=True)
                    raw_response = cleaned_text
                    truncated = (
                        is_output_truncated(model["key"], tokens)
                        or _response_cut_flag(retry_response)
                    )
                    if _is_model_error(retry_response):
                        is_model_err = True
                        dl_submit_error = (friendly or cleaned_text)[:2000]
                    else:
                        is_model_err = False
                        code_only = _extract_code_from_response(
                            cleaned_text, file_extension=effective_ext or ""
                        )
                        if code_only and effective_ext in (".i86", ".asm", ".mpc") and not has_language_marker(code_only, effective_ext):
                            code_only = ""
                        # Ретрай тоже мог обрезаться по пути к концевику.
                        if code_only and truncated and language_code_incomplete(code_only, effective_ext):
                            code_only = ""
                except Exception as retry_exc:  # noqa: BLE001
                    gen_seconds += round(perf_counter() - retry_started, 2)
                    # truncated НЕ завышаем: флаг ставился по факту обреза
                    # первого ответа; ретрай может сорваться и по иной причине
                    # (код не извлечён) — честная подпись в dl_comment.
                    logger.warning(
                        "ARM batch: no-code retry failed for model %s node_id=%s: %s",
                        model["key"], node_id, retry_exc,
                    )

            can_run_dl = bool(
                ctx["dl_test"] and code_only and effective_ext and ctx["session_id"]
            )
            if not code_only and junk_code:
                verdict = _VERDICT_FAILED
                failure_reason = _REASON_NO_CODE
                dl_test_comment = (
                    "Извлечённый текст не похож на программу языка "
                    "курса (нет структурных маркеров) — DL не тестировал"
                )
            elif not code_only:
                verdict = _VERDICT_FAILED
                # Ретрай тоже может упасть с ошибкой провайдера (429/500/
                # таймаут) — тогда кода нет НЕ из-за ответа модели, а из-за
                # СБОЯ модели: причина «не выкушен код» была бы враньём.
                # Раннер знает об этом по флагу is_model_err (его выставляет
                # ретрай-ветка выше).
                failure_reason = (
                    _REASON_MODEL_ERROR if is_model_err else _REASON_NO_CODE
                )
                if is_model_err:
                    dl_test_comment = (
                        "Сбой ответа модели при повторной попытке — "
                        "код не получен"
                    )
                else:
                    dl_test_comment = (
                        "Модель не успела вывести код — ответ оборван лимитом генерации"
                        if truncated
                        else "Не удалось извлечь код из ответа модели"
                    )
            elif can_run_dl:
                if not _acquire_dl_run_lock(dl_lock, ctx["run_id"]):
                    return None
                held_dl_lock = True
                # Имя файла решения — ПОДПИСАННОЕ: <модель>_<task_id>.<ext>
                # («Gemma4_12345.mcp»). taskId из get-task-info приоритетнее
                # node_id узла дерева; node_id — fallback для старых Task.
                pair_file_name = _pair_file_name(
                    model, task.task_id or node_id, effective_ext,
                    ctx.get("file_name") or "",
                )
                dl_result = _test_solution_on_dl(
                    ctx["session_id"], node_id, code_only, effective_ext,
                    task_id=task.task_id or 0,
                    run_id=ctx["run_id"],
                    course_id=ctx["course_id"],
                    delta=ctx.get("delta") or "",
                    file_name=pair_file_name,
                )
                # Отмена пришла во время поллинга DL — прерываем без записи
                # пары (вердикт не определён). Лок после DL-фазы удерживается
                # до записи пары — отпускаем его явно.
                if dl_result.get("cancelled") or _is_cancel_requested(ctx["run_id"]):
                    dl_lock.release()
                    return None
                dl_test_comment = dl_result.get("comment", "") or ""
                dl_submit_error = dl_result.get("submit_error", "") or ""
                # Номер проваленного теста — из вердикта DL (для отчёта).
                dl_test_number = _dl_failed_test_number(dl_test_comment)
                dl_verdict = dl_result.get("verdict")
                dl_queue_id = dl_result.get("queue_id", 0) or 0
                dl_delta_id = dl_result.get("delta_id", 0) or 0
                dl_delta_name = dl_result.get("delta_name", "") or ""
                # solved — только если DL явно подтвердил; иное → failed.
                verdict = dl_verdict if dl_verdict is not None else _VERDICT_FAILED
                # Таксономия сбоев: компиляция vs неправильный ответ vs
                # «не распознано» — по ТЕКСТУ комментария DL (канонический
                # классификатор dl_failure_reason_from_comment).
                if verdict == _VERDICT_SOLVED:
                    failure_reason = ""
                elif dl_result.get("unauthorized"):
                    # DL отклонил запрос (401): сессия DLSID истекла. Отдельная
                    # причина + понятная подсказка в тексте ошибки.
                    failure_reason = _REASON_DL_UNAUTHORIZED
                    dl_submit_error = (
                        f"{dl_submit_error} — {DL_UNAUTHORIZED_HINT}"
                        if dl_submit_error else DL_UNAUTHORIZED_HINT
                    )
                else:
                    failure_reason = _failure_reason_from_dl_comment(dl_test_comment)
                    if not failure_reason:
                        failure_reason = _REASON_UNDEFINED
                # НЕ решённая пара: забираем входные данные и эталонные
                # ответы ВСЕХ подтверждённых проваленных тестов (DL разрешает
                # выдачу не всегда — флаг canGetData). Данные компактные и
                # показываются в раскрытой карточке вместе с телом результата.
                if verdict != _VERDICT_SOLVED and dl_queue_id:
                    dl_test_data = fetch_failed_test_data(
                        ctx["session_id"], dl_queue_id, dl_test_comment,
                    )
            else:
                verdict = _VERDICT_FAILED
                failure_reason = _REASON_UNDEFINED
                dl_test_comment = (
                    "Не задано расширение файла для тестирования на DL "
                    "(выберите язык/расширение в форме запуска)"
                )

            status = "ok" if verdict == _VERDICT_SOLVED else "error"
            short_response = (friendly or cleaned_text)[:300] + (
                "..." if len(friendly or cleaned_text) > 300 else ""
            )
    except Exception as exc:
        exc_text = str(exc)
        friendly, detailed = humanize_model_error(exc_text, include_detail=True)
        verdict = _VERDICT_FAILED
        status = "error"
        failure_reason = _REASON_MODEL_ERROR
        short_response = friendly or f"Ошибка вызова модели: {exc_text}"
        raw_response = detailed or cleaned_text
        dl_submit_error = exc_text[:2000]
        if not gen_seconds:
            gen_seconds = round(perf_counter() - gen_started, 2)

    def _write_pair_row():
        """Запись результата пары + решение-кэш. Единый хвост для обеих веток
        ниже; лок держится на всё время записи."""
        duration = gen_seconds
        # Снимок фактически использованного промпта пары (старт «по
        # привязке» у задачи свой промпт); имя — из предзаполненного кэша.
        pair_prompt_id = None
        try:
            pair_prompt_id = int(task_prompt_id) if task_prompt_id else None
        except (TypeError, ValueError):
            pair_prompt_id = None
        pair_prompt_name = ""
        if pair_prompt_id:
            pair_prompt_name = ctx["prompt_name_cache"].get(pair_prompt_id, _prompt_display_name(pair_prompt_id))

        result_obj, _ = AIModelTestResult.objects.update_or_create(
            run=ctx["test_run"],
            model_key=model["key"],
            task=task,
            defaults={
                "model_title": model["title"],
                "status": status,
                "verdict": verdict,
                "failure_reason": failure_reason or "",
                "duration_seconds": duration,
                "tokens": tokens,
                "tokens_prompt": prompt_tokens,
                "short_response": short_response,
                "raw_response": raw_response or "",
                "code": code_only or "",
                "dl_comment": dl_test_comment or "",
                "dl_error": dl_submit_error or "",
                "dl_queue_id": dl_queue_id or 0,
                "dl_file_name": pair_file_name or "",
                "dl_test_data": json.dumps(dl_test_data, ensure_ascii=False) if dl_test_data else "",
                "delta_id": dl_delta_id or 0,
                "delta_name": dl_delta_name or "",
                "file_extension_snapshot": effective_ext or "",
                "topic_id_snapshot": task.topic_id,
                "topic_name_snapshot": topic_name,
                "prog_lang_snapshot": prog_lang_name,
                "prompt_id": pair_prompt_id,
                "prompt_name": pair_prompt_name,
                "truncated": bool(truncated),
                # Свежесть строки: повтор пары обновляет её — по этому полю
                # результаты сортируются «свежие сверху».
                "updated_at": timezone.now(),
            },
        )
        # Автосбор ошибочной программы при пакетном тестировании ARM (ТЗ).
        if verdict == _VERDICT_FAILED:
            try:
                from ai.services.find_error_collector import collect_from_arm_result
                collect_from_arm_result(
                    result_obj,
                    task=task,
                    course_id=ctx.get("course_id"),
                )
            except Exception:
                logger.exception(
                    "Не удалось сохранить FindErrorCase (arm_batch, run %s, node %s)",
                    ctx.get("run_id"), getattr(task, "node_id", None),
                )
        result_item = {
            "result_id": result_obj.pk,
            "task_id": task.id,
            "task_node_id": task.node_id,
            "task_name": task.name,
            "dl_url": dl_task_url(task.node_id, ctx["course_id"]),
            "model_key": model["key"],
            "model_title": model["title"],
            "duration": duration,
            "tokens": tokens,
            "tokens_prompt": prompt_tokens,
            "tokens_cached": cached_prompt_tokens,
            "short_response": short_response,
            "status": status,
            "verdict": verdict,
            "failure_reason": failure_reason or "",
            "failure_reason_label": AIModelTestResult.FAILURE_REASON_LABELS.get(
                failure_reason or "", ""
            ),
            "raw_response": raw_response,
            "code": code_only,
            "dl_comment": dl_test_comment,
            "dl_error": dl_submit_error,
            "dl_queue_id": dl_queue_id,
            "dl_file_name": pair_file_name or "",
            # Номер проваленного теста (из вердикта DL) — для отчёта.
            "dl_test_number": dl_test_number or 0,
            # Входные/выходные данные проваленного теста — только для НЕ
            # решённых пар (в карточке идут сразу после извлечённого кода).
            "dl_test_data": dl_test_data or [],
            "delta_id": dl_delta_id or 0,
            "delta_name": dl_delta_name or "",
            "file_extension": effective_ext or "",
            "topic_name": topic_name,
            # Путь в дереве DL — подпись темы, когда локальной темы нет.
            "tree_path": tree_path,
            # Скоуп статистики: язык прогона (в batch-прогоне язык один —
            # CLAUDE.md) + тема задачи, как в topic_id_snapshot.
            "programming_language_id": ctx["programming_language_id"],
            "topic_id": task.topic_id,
            "prog_lang_name": prog_lang_name,
            "prompt_id": pair_prompt_id,
            "prompt_name": pair_prompt_name,
            "truncated": bool(truncated),
            # Свежесть пары (epoch) — сортировка «свежие сверху» (см.
            # _sort_results_fresh_first). У живых элементов — время записи
            # строки, у строк из БД — AIModelTestResult.updated_at.
            "updated_ts": result_obj.updated_at.timestamp() if result_obj.updated_at else time.time(),
        }

        if ctx["save_solutions"] and verdict == _VERDICT_SOLVED:
            # «Решённые задачи»: та же запись кэша, что при пользовательском
            # тестировании (solution_cache.record_batch_solution). Сбои
            # кэша прогон не ломают; уже решённые (на этом языке) пропускаются.
            # Имя промпта — кэш по id: одна привязка обслуживает много задач.
            # Вызов под dl_lock: строго после DL-теста этой пары, до следующего —
            # паре моделей на одном node_id не перепутать «кто решил первым».
            if _save_batch_task_solution(
                task=task,
                model=model,
                code=code_only,
                dl_comment=dl_test_comment,
                file_extension=effective_ext,
                topic_name=topic_name,
                task_prompt_id=task_prompt_id,
                prompt_name_cache=ctx["prompt_name_cache"],
                course_id=ctx["course_id"],
                session_id=ctx["session_id"],
                created_by=ctx["user"],
                external_user_id=ctx["external_id"],
                programming_language_id=ctx["programming_language_id"],
                test_log=ctx["log"],
            ):
                result_item["saved_solution"] = True

        return result_item

    # Запись строки прогона — под тем же dl_lock: серийные записи результатов
    # (sqlite-тесты и «первый решённый побеждает» для кэша решений). Пары,
    # дошедшие до DL-фазы, уже держат лок — пишут под ним же; прочим
    # (сбой LLM / гейт мусора) лок берётся только на запись.
    if held_dl_lock:
        try:
            return _write_pair_row()
        finally:
            dl_lock.release()
    if _acquire_dl_run_lock(dl_lock, ctx["run_id"]):
        try:
            return _write_pair_row()
        finally:
            dl_lock.release()
    # Отмена пришла в ожидании лока записи — пара не пишется.
    return None


# ---------------------------------------------------------------- Prompt debug
#
# «Отладка промтов» (run_type=prompt_debug): пара решается обычным batch-путём,
# при провале DL модель-«редактор» дописывает короткое дополнение к промпту и
# задача решается заново — до успеха или исчерпания ``prompt_attempts``.
# Дополнения сохраняются ТОЛЬКО если пара в итоге решена (владелец: сервис
# ai/services/prompt_debug.py; раннер его оркестрирует).


def _load_prompt_for_debug(prompt_id):
    """Промпт пары (со shared) или None — «править нечего»."""
    from ai.models import Prompt

    if not prompt_id:
        return None
    try:
        pid = int(prompt_id)
    except (TypeError, ValueError):
        return None
    return Prompt.objects.select_related("shared_prompt").filter(pk=pid).first()


def _can_edit_prompt_for_debug(user, prompt):
    """ACL правки промпта без request (раннер работает в фоновом потоке)."""
    from ai.admin.permissions import can_edit_prompt

    try:
        return bool(can_edit_prompt(user, prompt))
    except Exception:  # noqa: BLE001 — права не должны ронять прогон
        logger.exception("ARM prompt debug: проверка прав на промпт упала")
        return False


def _prompt_debug_text(prompt, task_ctx, task, pending_additions):
    """Действующий текст промпта + НЕ закоммиченные дополнения этой пары."""
    from ai.services.prompt_debug import PROMPT_DEBUG_HEADER

    text = prompt.get_effective_text(
        "English", task_ctx["prog_lang_name"], task_ctx["topic_name"], task.statement, "",
    )
    pending = []
    for addition in pending_additions:
        needle = " ".join(str(addition or "").casefold().split())
        if needle and needle not in " ".join(text.casefold().split()):
            pending.append(addition)
    if not pending:
        return text
    if PROMPT_DEBUG_HEADER not in text:
        text = text.rstrip() + "\n\n" + PROMPT_DEBUG_HEADER
    return text + "".join("\n- " + addition for addition in pending)


def _accumulate_usage(usage, *, duration=0.0, tokens=0, prompt_tokens=0, tokens_cached=0):
    """Прибавить стоимость вызова к суммарному usage пары (in place)."""
    usage["duration"] = round(float(usage.get("duration") or 0) + float(duration or 0), 2)
    usage["tokens"] = int(usage.get("tokens") or 0) + int(tokens or 0)
    usage["prompt_tokens"] = int(usage.get("prompt_tokens") or 0) + int(prompt_tokens or 0)
    cached_total = int(usage.get("tokens_cached") or 0) + int(tokens_cached or 0)
    if cached_total or "tokens_cached" in usage:
        usage["tokens_cached"] = cached_total
    return usage


def _propose_prompt_addition(ctx, model, task_ctx, item, prompt_text):
    """Модель-редактор: короткое дополнение к промпту по провалу DL.

    Возвращает ``(addition, usage, error)``; пустое дополнение — редактор не
    смог (текст не по делу/сбой модели) — попытки пары останавливаются.
    Исключение провайдера ловится здесь и возвращается как ``error``: сбой
    редактора закрывает ПАРУ, а не цикл модели (см. ``_process_prompt_debug_pair``).
    """
    from ai.services.prompt_debug import build_debug_message, sanitize_addition

    task = task_ctx["task"]
    message = build_debug_message(
        current_prompt=prompt_text,
        task_statement=task.statement,
        code=item.get("code") or "",
        dl_comment=item.get("dl_comment") or "",
        raw_response=item.get("raw_response") or "",
        test_data=item.get("dl_test_data") or [],
    )
    client_id = (
        f"admin-prompt-debug-{ctx['user_id']}-{model['key']}-"
        f"{ctx['run_id']}-{task_ctx['node_id']}"
    )
    # Сбой вызова редактора НЕ должен валить цикл модели: без этой ловушки
    # исключение провайдера уносило всю модель (оставшиеся задачи не решались),
    # а пара оставалась без payload'а попыток — в UI было видно только
    # «Проверка: не решено». Пара честно закрывается, попытки сохраняются.
    usage = {"duration": 0.0, "tokens": 0, "prompt_tokens": 0}
    try:
        response, seconds = _call_model_with_retries(
            ctx, model, message, client_id, f"правка промпта: {task_ctx['task_name']}",
        )
    except Exception as exc:  # noqa: BLE001 — сбой модели, не прогона
        logger.exception("ARM prompt debug: вызов редактора упал")
        _append_run_log(
            ctx["run_id"],
            f"«{task_ctx['task_name']}» ({model['title']}): редактор промпта "
            f"не ответил — {str(exc)[:200] or 'ошибка провайдера'}",
        )
        return "", usage, str(exc)[:300]
    usage["duration"] = seconds
    if response is None:
        return "", usage, ""
    response_text, tokens = _extract_model_response(response)
    usage["tokens"] = tokens or 0
    usage["prompt_tokens"] = _extract_prompt_tokens(response) or 0
    cached_tokens = _extract_cached_prompt_tokens(response) or 0
    if cached_tokens:
        usage["tokens_cached"] = cached_tokens
    addition = sanitize_addition(_clean_model_text(response_text, ""))
    return addition, usage, ""


def _prompt_debug_item(ctx, task_ctx, model, *, payload, result_obj, status, verdict,
                       failure_reason, short_response="", duration=0.0, tokens=0,
                       prompt_tokens=0, tokens_cached=0):
    """result_item пары отладки в контракте batch-результата (UI общий)."""
    task = task_ctx["task"]
    return {
        "result_id": result_obj.pk if result_obj is not None else None,
        "task_id": task.id,
        "task_node_id": task.node_id,
        "task_name": task.name,
        "dl_url": dl_task_url(task.node_id, ctx["course_id"]),
        "model_key": model["key"],
        "model_title": model["title"],
        "duration": duration,
        "tokens": tokens,
        "tokens_prompt": prompt_tokens,
        "tokens_cached": tokens_cached,
        "short_response": short_response,
        "status": status,
        "verdict": verdict,
        "failure_reason": failure_reason or "",
        "failure_reason_label": AIModelTestResult.FAILURE_REASON_LABELS.get(
            failure_reason or "", ""
        ),
        "raw_response": "",
        "code": "",
        "dl_comment": "",
        "dl_error": "",
        "dl_queue_id": 0,
        "dl_file_name": "",
        "dl_test_number": 0,
        "dl_test_data": [],
        "delta_id": 0,
        "delta_name": "",
        "file_extension": task_ctx["effective_ext"] or "",
        "topic_name": task_ctx["topic_name"],
        "tree_path": task_ctx.get("tree_path") or "",
        "programming_language_id": ctx["programming_language_id"],
        "topic_id": task.topic_id,
        "prog_lang_name": task_ctx["prog_lang_name"],
        "prompt_id": payload.get("prompt_id"),
        "prompt_name": payload.get("prompt_name") or "",
        "truncated": False,
        "updated_ts": time.time(),
        "prompt_debug": payload,
        "skipped": True,
    }


def _write_prompt_debug_skipped(ctx, task_ctx, model, dl_lock, reason, prompt):
    """Пара пропущена: нет промпта / нет прав на его правку. Модель не зовём."""
    from ai.services.prompt_debug import empty_payload

    payload = empty_payload(
        prompt=prompt,
        max_attempts=_prompt_debug_loop_limit(ctx.get("prompt_attempts")),
        skipped=True,
        skip_reason=reason,
    )
    task = task_ctx["task"]
    result_obj, _ = AIModelTestResult.objects.update_or_create(
        run=ctx["test_run"],
        model_key=model["key"],
        task=task,
        defaults={
            "model_title": model["title"],
            "status": "error",
            "verdict": _VERDICT_SKIPPED,
            "failure_reason": _REASON_SKIPPED,
            "duration_seconds": 0.0,
            "tokens": 0,
            "tokens_prompt": 0,
            "short_response": reason,
            "raw_response": "",
            "code": "",
            "dl_comment": "",
            "dl_error": "",
            "dl_queue_id": 0,
            "dl_file_name": "",
            "dl_test_data": "",
            "file_extension_snapshot": task_ctx["effective_ext"] or "",
            "topic_id_snapshot": task.topic_id,
            "topic_name_snapshot": task_ctx["topic_name"],
            "prog_lang_snapshot": task_ctx["prog_lang_name"],
            "prompt_id": prompt.pk if prompt is not None else None,
            "prompt_name": payload["prompt_name"],
            "truncated": False,
            "prompt_debug": payload,
            "updated_at": timezone.now(),
        },
    )
    item = _prompt_debug_item(
        ctx, task_ctx, model, payload=payload, result_obj=result_obj,
        status="error", verdict=_VERDICT_SKIPPED, failure_reason=_REASON_SKIPPED,
        short_response=reason,
    )
    ctx["prompt_debug_skipped"].add((model["key"], task_ctx["node_id"]))
    ctx["prompt_debug_payloads"][(model["key"], task_ctx["node_id"])] = payload
    _append_run_log(
        ctx["run_id"],
        f"«{task_ctx['task_name']}» ({model['title']}): пропущено — {reason}",
    )
    return item


def _prompt_debug_attempt_label(attempt, max_attempts):
    """«3/5» или «3 (без ограничения)» — подпись попытки для журнала."""
    if max_attempts:
        return f"{attempt}/{max_attempts}"
    return f"{attempt} (без ограничения)"


def _prompt_debug_loop_limit(raw):
    """Лимит попыток пары: 0/пусто — БЕЗ ограничения (стоп — кнопка «Далее»)."""
    try:
        return max(0, int(raw or 0))
    except (TypeError, ValueError):
        return 0


def _is_pair_skip_requested(run_id, model_key, node_id):
    """Нажата ли «Далее» для этой пары (метку ставит ``request_prompt_debug_skip``)."""
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return False
        return (model_key, node_id) in (job.get("skipped_pairs") or set())


def request_prompt_debug_skip(run_id):
    """Кнопка «Далее»: пропустить ТЕКУЩИЕ пары всех моделей прогона.

    Возвращает число помеченных пар (0 — пары уже не выполняются). Метка
    живёт в живом job'е: воркер проверяет её на границе попыток и закрывает
    пару, не сохраняя правки (пара не решена).
    """
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job or job.get("run_type") != AIModelTestRun.RUN_TYPE_PROMPT_DEBUG:
            return 0
        skipped = job.setdefault("skipped_pairs", set())
        marked = 0
        for entry in job.get("model_progress") or []:
            node_id = entry.get("current_task_node_id")
            model_key = entry.get("model_key")
            if node_id and model_key and (model_key, node_id) not in skipped:
                skipped.add((model_key, node_id))
                marked += 1
        job["updated_at_ts"] = time.time()
        return marked


def _publish_live_result(run_id, item):
    """Показать незавершённую пару в живых результатах (прогресс отладки).

    НЕ завершает пару: ``completed_pairs`` считается только по строкам без
    ``_live``, а ``_mark_batch_pair_finished`` заменяет живую строку итоговой
    (upsert по ключу модель+задача). Так поллинг видит «Попытка 1 — не решено»
    ещё до того, как пара дорешает.
    """
    key = (item.get("model_key"), item.get("task_node_id"))
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return
        results = job.setdefault("results", [])
        live = dict(item)
        # Payload мутирует по ходу пары (попытки дописываются) — в снапшот
        # кладём стабильную копию, иначе уже отданный «живой» снимок
        # «дорисовывает» попытки, которых на момент снимка не было.
        live["prompt_debug"] = copy.deepcopy(item.get("prompt_debug") or {})
        live["_live"] = True
        for index, existing in enumerate(results):
            if (existing.get("model_key"), existing.get("task_node_id")) == key:
                results[index] = live
                break
        else:
            results.append(live)
        job["completed_pairs"] = sum(1 for row in results if not row.get("_live"))
        job["updated_at_ts"] = time.time()


def _publish_pair_started(ctx, task_ctx, model):
    """Показать пару в «Ответах моделей» СРАЗУ после старта.

    Без этого строка появлялась только по завершении пары (первые минуты
    прогона таблица пуста — оператор видит «результаты пропали», а после
    перезагрузки страницы пустой список выглядит как потеря данных).
    Строка живёт в ``job["results"]`` с флагом ``_live`` (в completed_pairs и
    в итоговую сводку не идёт) и заменяется итоговой по ключу
    (модель, задача) в ``_mark_batch_pair_finished``.
    """
    task = task_ctx["task"]
    run_id = ctx["run_id"]
    is_prompt_debug = ctx.get("run_type") == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG
    item = {
        # Итоговой строки в БД ещё нет — тело грузить некуда; карточка
        # показывает «выполняется…».
        "result_id": None,
        "task_id": task.id,
        "task_node_id": task.node_id,
        "task_name": task.name,
        "dl_url": dl_task_url(task.node_id, ctx.get("course_id")),
        "model_key": model["key"],
        "model_title": model["title"],
        "duration": 0.0,
        "tokens": 0,
        "tokens_prompt": 0,
        "short_response": "",
        "status": "running",
        "verdict": "",
        "failure_reason": "",
        "failure_reason_label": "",
        "truncated": False,
        "dl_queue_id": 0,
        "dl_file_name": "",
        "dl_test_number": 0,
        "has_test_data": False,
        "delta_id": 0,
        "delta_name": "",
        "file_extension": task_ctx.get("effective_ext") or "",
        "topic_name": task_ctx.get("topic_name") or "",
        "tree_path": task_ctx.get("tree_path") or "",
        "programming_language_id": ctx.get("programming_language_id"),
        "topic_id": task.topic_id,
        "prog_lang_name": task_ctx.get("prog_lang_name") or "",
        "prompt_id": task_ctx.get("prompt_id"),
        "prompt_name": "",
        "updated_ts": time.time(),
        "lazy_body": True,
        "has_prompt_debug": is_prompt_debug,
        "prompt_debug_state": {},
        "_live": True,
    }
    if is_prompt_debug:
        # Карточка сразу показывает, по какому промпту идёт отладка (попыток 0 —
        # первая ещё выполняется); сам payload заменяется итоговым.
        item["prompt_debug"] = {
            "prompt_id": task_ctx.get("prompt_id"),
            "prompt_name": "",
            "attempts": [],
            "committed": False,
        }

    key = (model["key"], task.node_id)
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return
        results = job.setdefault("results", [])
        for index, existing in enumerate(results):
            if (existing.get("model_key"), existing.get("task_node_id")) == key:
                results[index] = item
                break
        else:
            results.append(item)
        job["updated_at_ts"] = time.time()


def _drop_live_pair(run_id, model, task_ctx):
    """Убрать строку «выполняется…» пары, которая так и не дала результат.

    Иначе непредвиденный сбой пары оставил бы в таблице вечное «в работе».
    """
    key = (model["key"], task_ctx["node_id"])
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return
        results = job.get("results") or []
        job["results"] = [
            row for row in results
            if not (
                row.get("_live")
                and not row.get("result_id")
                and (row.get("model_key"), row.get("task_node_id")) == key
            )
        ]
        job["updated_at_ts"] = time.time()


def _store_prompt_debug_payload(ctx, task_ctx, model, item, payload):
    """Записать payload отладки пары в БД и в живые результаты.

    Вызывается после КАЖДОЙ попытки (а не только в конце): пользователь
    видит первую неудачу красной и каждое следующее дополнение промпта по
    мере их появления, а не готовый итог с проверкой.
    """
    usage = payload.get("usage") or {}
    result_id = (item or {}).get("result_id")
    if not result_id:
        result_id = (
            AIModelTestResult.objects.filter(
                run=ctx["test_run"], model_key=model["key"], task=task_ctx["task"],
            ).values_list("pk", flat=True).first()
        )
    if result_id:
        AIModelTestResult.objects.filter(pk=result_id).update(
            prompt_debug=payload,
            duration_seconds=usage.get("duration") or 0.0,
            tokens=usage.get("tokens") or 0,
            tokens_prompt=usage.get("prompt_tokens") or 0,
            updated_at=timezone.now(),
        )
    ctx["prompt_debug_payloads"][(model["key"], task_ctx["node_id"])] = payload
    if item is not None:
        item["result_id"] = item.get("result_id") or result_id
        item["prompt_debug"] = payload
        item["duration"] = usage.get("duration") or 0.0
        item["tokens"] = usage.get("tokens") or 0
        item["tokens_prompt"] = usage.get("prompt_tokens") or 0
        item["updated_ts"] = time.time()
        _publish_live_result(ctx["run_id"], item)
    return item


def _run_prompt_debug_attempts(ctx, task_ctx, model, dl_lock, prompt, payload, state):
    """Цикл попыток пары: решить → дополнить промпт → решить заново.

    Мутирует ``payload`` (попытки, usage) и ``state`` (item/solved/additions).
    Каждая попытка — обычный ``_process_batch_pair`` (все гейты: мусор, обрез,
    авто-ретрай, DL-тест, таксономия, данные теста) с сообщением из
    АКТУАЛЬНОГО промпта (перечитывается из БД: другие пары/модели успевают
    закоммитить свои дополнения) плюс несохранённые дополнения этой пары.
    """
    task = task_ctx["task"]
    max_attempts = payload["max_attempts"]
    usage = payload["usage"]
    attempt = 0
    while True:
        attempt += 1
        fresh = _load_prompt_for_debug(prompt.pk)
        if fresh is not None:
            prompt = fresh
        prompt_text = _prompt_debug_text(prompt, task_ctx, task, state["additions"])
        pair_ctx = dict(task_ctx)
        pair_ctx["solve_message_override"] = _compose_solve_message(
            prompt_text, task.statement, task_ctx["prog_lang_name"],
            task_ctx["topic_name"], ctx["ui_language"],
            file_extension=task_ctx["effective_ext"],
        )
        # Копия ctx: save_solutions=False — промежуточный код не должен
        # попадать в кэш, промпт ещё не сохранён.
        attempt_ctx = dict(ctx)
        attempt_ctx["save_solutions"] = False
        item = _process_batch_pair(attempt_ctx, pair_ctx, model, dl_lock)
        if item is None:
            state["cancelled"] = True
            return
        state["item"] = item
        _accumulate_usage(
            usage,
            duration=item.get("duration") or 0,
            tokens=item.get("tokens") or 0,
            prompt_tokens=item.get("tokens_prompt") or 0,
            tokens_cached=item.get("tokens_cached") or 0,
        )
        solved = item.get("verdict") == _VERDICT_SOLVED
        state["solved"] = solved
        payload["attempts"].append({
            "attempt": attempt,
            "verdict": item.get("verdict") or _VERDICT_FAILED,
            "dl_comment": (item.get("dl_comment") or "")[:2000],
            # Вход/эталон проваленного теста — те же данные, что уходят
            # редактору промпта (build_debug_message): в карточке видно, НА
            # каком именно входе модель ошиблась в этой попытке.
            "test_data": item.get("dl_test_data") or [],
            "addition": "",
            "applied": False,
        })
        label = _prompt_debug_attempt_label(attempt, max_attempts)
        if solved:
            _append_run_log(
                ctx["run_id"],
                f"«{task_ctx['task_name']}» ({model['title']}): решено "
                f"с попытки {label}",
            )
            break
        reason = item.get("failure_reason_label") or item.get("failure_reason") or ""
        _append_run_log(
            ctx["run_id"],
            f"«{task_ctx['task_name']}» ({model['title']}): попытка "
            f"{label} не решена — {reason or 'причина не распознана'}",
        )
        # Попытка видна в UI сразу (красная плашка «Не решено»), не только
        # в готовом итоге пары.
        _store_prompt_debug_payload(ctx, task_ctx, model, item, payload)
        if max_attempts and attempt >= max_attempts:
            payload["stopped"] = f"Исчерпан лимит попыток ({max_attempts})"
            break
        if _is_pair_skip_requested(ctx["run_id"], model["key"], task_ctx["node_id"]):
            payload["stopped"] = "Пара пропущена по кнопке «Далее»"
            payload["stopped_by_user"] = True
            _append_run_log(
                ctx["run_id"],
                f"«{task_ctx['task_name']}» ({model['title']}): пропущено по "
                "кнопке «Далее» — переходим к следующей задаче",
            )
            break
        # Провал не от DL (сбой модели / протухший DLSID / нет кода от модели) —
        # правка промпта тут не поможет.
        if not (item.get("dl_comment") or "") or item.get("failure_reason") in (
            _REASON_MODEL_ERROR, _REASON_DL_UNAUTHORIZED,
        ):
            payload["stopped"] = (
                "Правка промпта не поможет: "
                + (item.get("failure_reason_label") or "это не провал DL")
            )
            break
        addition, editor_usage, editor_error = _propose_prompt_addition(
            ctx, model, task_ctx, item, prompt_text,
        )
        _accumulate_usage(usage, **editor_usage)
        if editor_error:
            payload["stopped"] = f"Редактор промпта не ответил: {editor_error}"
            break
        if not addition:
            payload["stopped"] = "Редактор не предложил дополнение"
            _append_run_log(
                ctx["run_id"],
                f"«{task_ctx['task_name']}» ({model['title']}): редактор не предложил "
                "дополнение — попытки остановлены",
            )
            break
        state["additions"].append(addition)
        payload["attempts"][-1]["addition"] = addition
        _store_prompt_debug_payload(ctx, task_ctx, model, item, payload)
        _append_run_log(
            ctx["run_id"],
            f"«{task_ctx['task_name']}» ({model['title']}): промпт дополнен, "
            f"повтор {_prompt_debug_attempt_label(attempt + 1, max_attempts)}",
        )


def _commit_prompt_additions_with_retry(prompt_id, additions, user, *, attempts=2):
    """Коммит правок промпта с одним повтором на транзиентный сбой.

    Пара уже РЕШЕНА по дополненному промпту — потерять правку из-за разового
    сбоя БД нельзя («промпт не изменился» при зелёной паре). Повтор безопасен:
    ``commit_prompt_additions`` идемпотентен (дедуп по тексту).
    """
    from ai.services.prompt_debug import commit_prompt_additions

    for attempt in range(attempts):
        try:
            return commit_prompt_additions(prompt_id, additions, user=user)
        except Exception:  # noqa: BLE001 — сбой коммита не должен валить пару
            # Техническая причина (SQL и т. п.) — только в лог: пользователю она
            # ничего не говорит, а в карточке пары выводится человеческий текст.
            logger.exception(
                "ARM prompt debug: коммит промпта не удался (попытка %s)", attempt + 1,
            )
    return False, (
        "Правки не записаны: сбой при сохранении промпта. "
        "Техническая причина — в журнале прогона; пару можно запустить заново."
    ), {}


def _finish_prompt_debug_pair(ctx, task_ctx, model, payload, state):
    """Итог пары: коммит успешных правок + запись payload. Возвращает item.

    Коммит — только если пара В ИТОГЕ решена (и не отменена); иначе правки
    остаются лишь в payload (в UI — «предложено, но не сохранено»). Из
    накопленных дополнений сохраняется только последнее (см. ниже).
    ``None`` — прогон отменён, цикл модели завершается.
    """
    item = state.get("item")
    additions = state.get("additions") or []
    solved = bool(state.get("solved")) and not state.get("cancelled")
    if additions and solved:
        # В промпт идёт ТОЛЬКО последнее дополнение — то, при котором пара
        # прошла. Пока пара шла failed→failed, её вердикт DL не менялся, значит
        # предыдущие дополнения ничего не дали: сохранять их — значит копить в
        # ОБЩЕМ промпте неподтверждённый текст (на практике — 4 пересказа
        # одного правила за один прогон), который затем действует на все задачи
        # с этой привязкой. Эффект сохранённого текста отдельно меряет
        # проверочный проход; тексты несработавших дополнений остаются в
        # payload и видны в карточке пары.
        ok, error, info = _commit_prompt_additions_with_retry(
            payload["prompt_id"], additions[-1:], ctx.get("user"),
        )
        if ok:
            payload["committed"] = True
            saved = list(info.get("appended") or []) + list(
                info.get("already_present") or []
            )
            for entry in payload["attempts"]:
                if not entry.get("addition"):
                    continue
                entry["applied"] = entry["addition"] in saved
                if not entry["applied"]:
                    # Не сработало: пара решилась только позже (или другим
                    # дополнением). UI объясняет это отдельной подписью.
                    entry["ineffective"] = True
            _append_run_log(
                ctx["run_id"],
                f"Промпт «{payload['prompt_name']}» дополнен "
                f"({len(info.get('appended') or [])} новых) — правки сохранены",
            )
        else:
            payload["commit_error"] = error
            _append_run_log(
                ctx["run_id"],
                f"Промпт «{payload['prompt_name']}» НЕ сохранён: {error}",
            )
    elif additions and not state.get("cancelled"):
        payload["commit_error"] = "Задача не решена — правки не сохранены"
        _append_run_log(
            ctx["run_id"],
            f"«{task_ctx['task_name']}» ({model['title']}): задача не решена — "
            "правки промпта не сохранены",
        )
    _store_prompt_debug_payload(ctx, task_ctx, model, item, payload)
    if state.get("cancelled"):
        return None
    return item


def _process_prompt_debug_pair(ctx, task_ctx, model, dl_lock, context_block=""):
    # context_block принимается ради единого контракта _PAIR_PROCESSORS и
    # НЕ применяется: «Отладка промтов» проверяет сам промпт, память/few-shot
    # исказили бы сравнение попыток.
    """Пара «Отладки промтов»: решить → дополнить промпт → решить заново.

    Пара обязана закрыться ВСЕГДА и с payload'ом: сбой редактора/провайдера
    ловится здесь, попытки успевают записаться (``_store_prompt_debug_payload``
    после каждой), а коммит делается в ``_finish_prompt_debug_pair``. Раньше
    исключение редактора уносило весь цикл модели, и в UI оставался только
    результат проверочного прохода — «промпт не менялся».

    Закрытие пары (коммит + запись payload) — ВНУТРИ try: сбой записи не
    должен ни валить цикл модели, ни оставлять пару без payload'а, иначе
    проверка показывала бы «основной проход не выполнялся».
    """
    from ai.services.prompt_debug import empty_payload

    payload = empty_payload(max_attempts=_prompt_debug_loop_limit(ctx.get("prompt_attempts")))
    state = {"item": None, "solved": False, "additions": [], "cancelled": False}
    try:
        prompt = _load_prompt_for_debug(task_ctx.get("prompt_id"))
        if prompt is None:
            return _write_prompt_debug_skipped(
                ctx, task_ctx, model, dl_lock,
                "у задачи нет промпта (нет привязки) — править нечего", None,
            )
        if not _can_edit_prompt_for_debug(ctx.get("user"), prompt):
            from ai.core.i18n import get_localized_name

            return _write_prompt_debug_skipped(
                ctx, task_ctx, model, dl_lock,
                f"нет прав на редактирование промпта "
                f"«{get_localized_name(prompt, 'Русский', 'prompt_name')}»",
                prompt,
            )
        payload = empty_payload(prompt=prompt, max_attempts=payload["max_attempts"])
        _run_prompt_debug_attempts(
            ctx, task_ctx, model, dl_lock, prompt, payload, state,
        )
        return _finish_prompt_debug_pair(ctx, task_ctx, model, payload, state)
    except Exception as exc:  # noqa: BLE001 — сбой пары не должен валить модель
        logger.exception("ARM prompt debug: пара упала с исключением")
        payload["stopped"] = (
            "Отладка пары прервана сбоем: "
            + (str(exc)[:300] or exc.__class__.__name__)
        )
        _append_run_log(
            ctx["run_id"],
            f"«{task_ctx['task_name']}» ({model['title']}): отладка прервана "
            f"сбоем — {str(exc)[:200] or exc.__class__.__name__}",
        )
        # Повторно коммитить не пытаемся (сбой мог случиться ПОСЛЕ коммита):
        # только дописываем payload, чтобы пара не осталась «без основного
        # прохода» в проверке и в карточке.
        try:
            _store_prompt_debug_payload(ctx, task_ctx, model, state.get("item"), payload)
        except Exception:  # noqa: BLE001 — запись уже не спасти, цикл важнее
            logger.exception("ARM prompt debug: payload пары не записан")
        return state.get("item")


def _attach_prompt_debug_verification(ctx, model, task_ctx, item):
    """Проверочный проход: вердикт в payload + суммарный usage пары."""
    from ai.services.prompt_debug import empty_payload

    key = (model["key"], task_ctx["node_id"])
    payload = ctx["prompt_debug_payloads"].get(key)
    if payload is None:
        row = AIModelTestResult.objects.filter(
            pk=item.get("result_id"),
        ).values("prompt_debug").first()
        payload = (row or {}).get("prompt_debug") or {}
    if not payload:
        # Пары не было в основном проходе (цикл модели упал до неё) — честная
        # пометка вместо пустого блока «Отладка промпта» с одной проверкой.
        payload = empty_payload(
            prompt=_load_prompt_for_debug(item.get("prompt_id")),
            max_attempts=_prompt_debug_loop_limit(ctx.get("prompt_attempts")),
        )
        payload["note"] = (
            "Основной проход по паре не выполнялся — показан только результат проверки."
        )
    payload["verification"] = {
        "verdict": item.get("verdict") or _VERDICT_FAILED,
        "dl_comment": (item.get("dl_comment") or "")[:2000],
        # Провал проверки тоже показываем с входом/эталоном — иначе видно
        # только «не решено», без того, на чём именно.
        "test_data": item.get("dl_test_data") or [],
    }
    usage = payload.get("usage") or {"duration": 0.0, "tokens": 0, "prompt_tokens": 0}
    _accumulate_usage(
        usage,
        duration=item.get("duration") or 0,
        tokens=item.get("tokens") or 0,
        prompt_tokens=item.get("tokens_prompt") or 0,
        tokens_cached=item.get("tokens_cached") or 0,
    )
    payload["usage"] = usage
    if item.get("result_id"):
        AIModelTestResult.objects.filter(pk=item["result_id"]).update(
            prompt_debug=payload,
            duration_seconds=usage["duration"],
            tokens=usage["tokens"],
            tokens_prompt=usage["prompt_tokens"],
            updated_at=timezone.now(),
        )
    item["prompt_debug"] = payload
    item["duration"] = usage["duration"]
    item["tokens"] = usage["tokens"]
    item["tokens_prompt"] = usage["prompt_tokens"]
    item["tokens_cached"] = usage.get("tokens_cached") or 0
    ctx["prompt_debug_payloads"][key] = payload
    verdict = payload["verification"]["verdict"]
    _append_run_log(
        ctx["run_id"],
        f"Проверка «{task_ctx['task_name']}» ({model['title']}): "
        + ("решено" if verdict == _VERDICT_SOLVED else "не решено"),
    )
    return item


def _merge_verification_item(run_id, model_index, item):
    """Заменить элемент пары в job["results"] результатом проверки.

    НЕ ``_mark_batch_pair_finished(item)``: пара уже учтена основным проходом,
    повторная запись задвоила бы её в отчёте и в ``entry["done"]``.
    """
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return
        results = job.setdefault("results", [])
        key = (item.get("model_key"), item.get("task_node_id"))
        for index, existing in enumerate(results):
            if (existing.get("model_key"), existing.get("task_node_id")) == key:
                results[index] = item
                break
        else:
            results.append(item)
        job["completed_pairs"] = sum(1 for row in results if not row.get("_live"))
        job["updated_at_ts"] = time.time()


def _mark_prompt_debug_verification_started(run_id, model_index):
    """Проверочный проход модели: прогресс снова «running»."""
    with _jobs_lock:
        job = _jobs.get(run_id)
        if not job:
            return
        entry = _batch_progress_entry(job, model_index)
        if entry:
            entry["status"] = "running"
            entry["current_task_node_id"] = ""
            entry["current_task_name"] = ""
        job["completed_models"] = sum(
            1 for e in (job.get("model_progress") or [])
            if e.get("status") != "running"
        )
        job["verification_started"] = True
        job["updated_at_ts"] = time.time()


def _run_prompt_debug_verification_loop(ctx, model, model_index, dl_lock):
    """Проверка после правок: все пары модели решаются заново по итоговым промптам."""
    _close_stale_connections_if_safe()
    run_id = ctx["run_id"]
    try:
        _mark_prompt_debug_verification_started(run_id, model_index)
        for task_ctx in ctx["task_ctxs"]:
            if (model["key"], task_ctx["node_id"]) in ctx["prompt_debug_skipped"]:
                continue
            if _is_cancel_requested(run_id):
                break
            if not _wait_resume(run_id):
                break
            _mark_batch_pair_started(run_id, model_index, model, task_ctx)
            # Обычный batch-путь: промпт читается из БД — уже с правками.
            item = _process_batch_pair(ctx, task_ctx, model, dl_lock)
            if item is not None:
                _attach_prompt_debug_verification(ctx, model, task_ctx, item)
                _merge_verification_item(run_id, model_index, item)
            # Только сброс «текущей задачи» (item=None) — пара не задваивается.
            _mark_batch_pair_finished(run_id, model_index)
            if item is None:
                break
    except Exception:
        logger.exception("ARM prompt debug: проверочный цикл модели %s упал", model["key"])
        _mark_batch_model_failed(run_id, model_index)
    finally:
        _mark_batch_model_finished(run_id, model_index)
        _close_stale_connections_if_safe()


def _run_prompt_debug_verification(ctx, ordered_models, dl_lock):
    """Проверочная фаза после основного прохода (до финализации)."""
    _append_run_log(
        ctx["run_id"],
        "Проверка после правок промптов: пары решаются заново по итоговым промптам",
    )
    if len(ordered_models) == 1:
        _run_prompt_debug_verification_loop(ctx, ordered_models[0], 0, dl_lock)
        return
    threads = [
        threading.Thread(
            target=_run_prompt_debug_verification_loop,
            args=(ctx, model, model_index, dl_lock),
            name=f"arm-prompt-debug-verify-{ctx['run_id'][:8]}-{model['key']}",
            daemon=True,
        )
        for model_index, model in enumerate(ordered_models)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()


def _prompt_debug_report_stats(results):
    """Счётчики «Отладки промтов» для отчёта и подсказок.

    Работает и по полным payload'ам, и по лёгким строкам: в лёгком снапшоте
    ``prompt_debug`` не тащится, но ``prompt_debug_state`` несёт те же
    признаки (коммит / попытки / вердикт проверки / исправлено), поэтому
    «Сводка» не обнуляется на завершённом прогоне, открытом с сервера.
    """
    committed = 0
    skipped = 0
    fixed = 0
    checked = 0
    verified_solved = 0
    regressed = 0
    prompt_ids = set()
    for row in results or []:
        payload = row.get("prompt_debug")
        if isinstance(payload, dict) and payload:
            attempts = payload.get("attempts") or []
            verification = payload.get("verification") or {}
            was_committed = bool(payload.get("committed"))
            fixed_flag = _is_prompt_debug_fixed(payload)
            was_skipped = bool(payload.get("skipped"))
            last_verdict = (attempts[-1].get("verdict") or "") if attempts else ""
            prompt_id = payload.get("prompt_id")
        else:
            state = row.get("prompt_debug_state") or {}
            if not state:
                continue
            verification = (
                {"verdict": state.get("verification") or ""}
                if state.get("verification") else {}
            )
            was_committed = bool(state.get("committed"))
            fixed_flag = bool(state.get("fixed"))
            was_skipped = bool(state.get("skipped"))
            last_verdict = state.get("last_verdict") or ""
            prompt_id = None  # в лёгком снапшоте ID промпта нет
        if was_committed:
            committed += 1
            if prompt_id:
                prompt_ids.add(prompt_id)
        if fixed_flag:
            fixed += 1
        if was_skipped:
            skipped += 1
        if verification.get("verdict"):
            checked += 1
            if verification["verdict"] == _VERDICT_SOLVED:
                verified_solved += 1
            elif last_verdict == _VERDICT_SOLVED:
                regressed += 1
    fixed_results = _prompt_debug_fixed_results(results)
    return {
        "prompts_updated": len(prompt_ids),
        "committed_pairs": committed,
        # «Сначала не прошло — после правки промпта прошло».
        "fixed": fixed,
        "fixed_by_topic": _prompt_debug_fixed_by_topic(fixed_results),
        "skipped_pairs": skipped,
        "verification": {
            "checked": checked,
            "solved": verified_solved,
            "failed": checked - verified_solved,
            "regressed": regressed,
        },
    }


def _attach_prompt_debug_report(report, results, stats=None):
    """Секция ``prompt_debug`` + подсказки в отчёт (живой и сохранённый).

    ``stats`` — готовые цифры (у завершённого прогона они посчитаны по полным
    payload'ам и сохранены в ``AIModelTestRun.report``; пересчёт по лёгкому
    снапшоту не знает ID промптов и дал бы меньше).
    """
    if not report:
        return report
    stats = dict(stats or _prompt_debug_report_stats(results))
    # Сохранённые отчёты старых прогонов (до появления статистики
    # «исправлено») не имеют части ключей — достраиваем форму, иначе
    # открытие страницы падало KeyError'ом.
    stats.setdefault("prompts_updated", 0)
    stats.setdefault("committed_pairs", 0)
    stats.setdefault("fixed", 0)
    stats.setdefault("fixed_by_topic", [])
    stats.setdefault("skipped_pairs", 0)
    verification = dict(stats.get("verification") or {})
    verification.setdefault("checked", 0)
    verification.setdefault("solved", 0)
    verification.setdefault("failed", 0)
    verification.setdefault("regressed", 0)
    stats["verification"] = verification
    report["prompt_debug"] = stats
    hints = report.setdefault("hints", [])
    if stats["fixed"]:
        hints.append(
            f"Исправлено правкой промпта: {stats['fixed']} пар — сначала не "
            "прошло, после дополнения промпта прошло."
        )
    if stats["prompts_updated"]:
        hints.append(f"Промптов дополнено: {stats['prompts_updated']}.")
    if verification["checked"]:
        hints.append(
            "Проверка после правок промптов: решено "
            f"{verification['solved']} из {verification['checked']} пар."
        )
    if verification["regressed"]:
        hints.append(
            "Перестали решаться после проверки: "
            f"{verification['regressed']}."
        )
    return report


def _close_stale_connections_if_safe():
    """Чистка протухших коннектов воркера без разрыва TestCase-транзакции.

    close_old_connections() при CONN_MAX_AGE=0 считает ЗАКРЫТЫМ любой
    коннект (close_at≈сейчас), поэтому вызов в начале/в конце model-цикла
    умирал для тестового потока: TestCase держит atomic на этом же
    коннекте — закрытие внутри atomic оставляет оборванный коннект, и все
    последующие запросы пары/финализации падали
    «InterfaceError: connection already closed» (33 теста arm/batch-пакета
    не запускались ни изолированно, ни в полном сьюте на чистой базе).
    Прод-воркер работает в autocommit — там чистка легитимна и нужна.
    Вызываем close_old_connections() только когда atomic нет."""
    from django.db import connection
    try:
        if connection.get_autocommit():
            close_old_connections()
    except Exception:
        # Спорные состояния не должны ронять прогон — в крайнем случае
        # чистку пропускаем (это hygiene, не функциональность).
        pass


#: Процессор пары по типу прогона (полиморфизм вместо ветвления по run_type).
_PAIR_PROCESSORS = {
    AIModelTestRun.RUN_TYPE_BATCH: _process_batch_pair,
    AIModelTestRun.RUN_TYPE_PROMPT_DEBUG: _process_prompt_debug_pair,
}


def _run_batch_model_loop(ctx, model, model_index, dl_lock):
    """Цикл ОДНОЙ модели по её задачам — таргет model-потока (или inline при N=1).

    Модели независимы: «решил задачу → сразу следующая», остальные модели не
    ожидаются; перекрывается генерация кода — фаза DL сериализована
    ``dl_lock``. Прогресс модели ведётся в job["model_progress"][model_index]
    (мутации — только под _jobs_lock); падение цикла одной модели с
    исключением не задевает остальные и не валит прогон в FAILED
    (финализация добавит примечание в batch_error_message).

    Процессор пары выбирается по типу прогона (``_PAIR_PROCESSORS``):
    «Отладка промтов» — своя пара, остальное — обычная (без ветвлений).
    """
    _close_stale_connections_if_safe()
    run_id = ctx["run_id"]
    processor = _PAIR_PROCESSORS.get(ctx.get("run_type"), _process_batch_pair)
    # Память прогона — только batch (у «Отладки промтов» свой сценарий).
    # Чекбокс «учитывать решённые задачи» снят → контекст не подмешиваем
    # вовсе: модели получают только промпт и условие задачи.
    memory_enabled = (
        ctx.get("run_type") == AIModelTestRun.RUN_TYPE_BATCH
        and ctx.get("use_solution_examples", True)
    )
    ui_language = ctx.get("ui_language") or "Русский"
    memory_entries: list = []
    try:
        # execution_ctxs — тот же набор задач, сгруппированный по общему
        # префиксу промпта (кэш провайдера); порядок прогресса/отчёта не важен.
        for task_ctx in ctx.get("execution_ctxs") or ctx["task_ctxs"]:
            # Перезапуск: у задачи фиксированный список моделей (только
            # нерешённые пары) — остальные модели пропускаются.
            if ctx["rerun_pairs"] is not None and model["key"] not in (
                ctx["rerun_pairs"].get(task_ctx["node_id"]) or ()
            ):
                continue
            if _is_cancel_requested(run_id):
                break
            # Пауза — на границе пар: in-flight пара выше доживает, следующая
            # не стартует до снятия паузы.
            if not _wait_resume(run_id):
                break
            _mark_batch_pair_started(run_id, model_index, model, task_ctx)
            # Строка «выполняется…» — сразу, а не по завершении пары: иначе
            # первые минуты прогона таблица «Ответы моделей» пуста.
            _publish_pair_started(ctx, task_ctx, model)
            # Контекст пары: опыт этой модели в прогоне + few-shot по теме.
            # Вставляется перед финальной инструкцией формата (её контракт
            # «ровно один ```-блок в конце» должен остаться последним).
            context_block = ""
            if memory_enabled:
                blocks = (
                    _build_batch_memory_block(memory_entries, ui_language),
                    task_ctx.get("fewshot_block") or "",
                )
                context_block = "\n\n".join(block for block in blocks if block)
            try:
                item = processor(
                    ctx, task_ctx, model, dl_lock, context_block=context_block,
                )
            except Exception as exc:  # noqa: BLE001 — сбой ПАРЫ, не модели
                # Непредвиденный сбой одной пары не должен обрывать цикл
                # модели: иначе оставшиеся задачи вообще не решаются (в
                # «Отладке промтов» проверка показывала бы их как «основной
                # проход не выполнялся», а промпт не правился).
                logger.exception(
                    "ARM batch: пара «%s» (%s) упала",
                    task_ctx.get("task_name"), model["key"],
                )
                _append_run_log(
                    run_id,
                    f"«{task_ctx.get('task_name')}» ({model['title']}): сбой пары — "
                    f"{str(exc)[:200] or exc.__class__.__name__}",
                )
                _drop_live_pair(run_id, model, task_ctx)
                _mark_batch_pair_failed(run_id, model_index, exc)
                _mark_batch_pair_finished(run_id, model_index)
                continue
            _mark_batch_pair_finished(run_id, model_index, item)
            # Память модели: факт проверки пары на DL, без кода (код новой
            # задачи модель должна написать сама). Храним последние N.
            if item is not None and memory_enabled:
                memory_entries.append({
                    "task_name": task_ctx.get("task_name") or "",
                    "topic_name": task_ctx.get("topic_name") or "",
                    "solved": item.get("verdict") == _VERDICT_SOLVED,
                    "failure_reason_label": item.get("failure_reason_label") or "",
                })
                if len(memory_entries) > _BATCH_MEMORY_LIMIT:
                    del memory_entries[:-_BATCH_MEMORY_LIMIT]
            if item is None:
                # Отмена — модель прекращает работу; записанные другими
                # моделями результаты остаются.
                break
    except Exception:
        logger.exception("ARM batch: цикл модели %s упал", model["key"])
        _mark_batch_model_failed(run_id, model_index)
    finally:
        _mark_batch_model_finished(run_id, model_index)
        _close_stale_connections_if_safe()

def _finalize_batch_run(ctx, *, record_stats, rerun, rerun_pairs):
    """Финализация batch-прогона: ОДИН раз, после join всех model-потоков.

    Отчёт из in-memory результатов (или БД при evict; у перезапуска — всегда
    из БД), guard «не перетираем отмену», AIRequestLog, AIModelTestRun,
    record_batch_solve_stats. Модели, чьи циклы упали с исключением, прогон
    НЕ валят в FAILED (модели независимы) — примечание добавляется в
    batch_error_message и лог становится Error.
    """
    run_id = ctx["run_id"]
    test_run = ctx["test_run"]
    log = ctx["log"]
    start_time = ctx["start_time"]
    is_prompt_debug = ctx.get("run_type") == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG
    model_loop_errors: list = []
    pair_error_entries: list = []
    cancelled = False

    # Finalize: build report from in-memory results (or DB if evicted).
    # Перезапуск: сводка ВСЕГДА из БД — job["results"] содержит только пары
    # перезапуска, а вердикты вливались в тот же прогон (update_or_create).
    results = []
    db_results = _batch_results_from_db(test_run) if rerun else []
    # Отмена worker-прогона приходит из web через БД, а не через локальный job.
    db_cancelled = _db_run_status(run_id) == AIModelTestRun.STATUS_CANCELLED
    with _jobs_lock:
        job = _jobs.get(run_id)
        evicted = job is None
        if not evicted:
            # cancel_arm_run мог уже перевести job в cancelled (мгновенный
            # flip). Не перетираем отмену обратно в completed — сохраняем
            # cancelled, чтобы UI корректно показал «Прервано».
            was_cancelled = job.get("cancelled", False) or db_cancelled
            # Строки-заглушки «выполняется…» (пара стартовала, но результат не
            # отдан — отмена/сбой цикла) в завершённом прогоне не остаются:
            # иначе карточка вечно показывала бы решающуюся пару. Строки с
            # result_id (незавершённый цикл попыток отладки) сохраняются.
            job["results"] = [
                row for row in (job.get("results") or [])
                if not (row.get("_live") and not row.get("result_id"))
            ]
            report_source = db_results if rerun else (job.get("results") or [])
            cache_line = _ollama_cache_stats_line(report_source)
            if cache_line:
                # Уже под _jobs_lock: _append_run_log звать нельзя (нереентерабельный).
                job.setdefault("log_lines", []).append({
                    "ts": time.time(), "text": cache_line,
                })
                job["updated_at_ts"] = time.time()
            job["report"] = _build_batch_report(
                report_source,
                run_topic_id=test_run.topic_id,
                run_topic_name=test_run.topic_name,
            )
            # Журнал прогона — в отчёт (он и сохраняется в БД ниже).
            job["report"] = _attach_log_lines(job["report"], job.get("log_lines"))
            # Карточка «Прогон» (время): у перезапуска — исходный started_at,
            # у обычного прогона — job.created_at_ts; финиш — момент
            # финализации (updated_at_ts, ставится ниже).
            _attach_run_meta(
                job["report"],
                (test_run.started_at.timestamp() if test_run.started_at else None)
                if rerun else job.get("created_at_ts"),
                time.time(),
            )
            if is_prompt_debug:
                _attach_prompt_debug_report(job["report"], report_source)
            job["status"] = "cancelled" if was_cancelled else "completed"
            if was_cancelled:
                job["cancelled"] = True
            cancelled = was_cancelled
            model_loop_errors = [
                entry for entry in (job.get("model_progress") or [])
                if entry.get("status") == "error"
            ]
            # Пары, у которых непредвиденный сбой не дал записать результат:
            # цикл модели при этом ДОШЁЛ до конца, но прогон не успешный.
            pair_error_entries = [
                entry for entry in (job.get("model_progress") or [])
                if entry.get("pair_errors")
            ]
            job["updated_at_ts"] = time.time()
            results = list(job.get("results") or [])
            report = job["report"]

    if evicted:
        db_results = _batch_results_from_db(test_run)
        report = _build_batch_report(
            db_results,
            run_topic_id=test_run.topic_id,
            run_topic_name=test_run.topic_name,
        )
        # Журнал прогона — из сохранённого отчёта (job уже вытеснен).
        report = _attach_log_lines(report, (test_run.report or {}).get("log_lines"))
        _attach_run_meta(
            report,
            test_run.started_at.timestamp() if test_run.started_at else None,
            timezone.now().timestamp(),
        )
        if is_prompt_debug:
            _attach_prompt_debug_report(report, db_results)

    end_time = timezone.now()
    if evicted or rerun:
        batch_results = db_results
    else:
        batch_results = results
    any_ok_batch = any(r.get("status") == "ok" for r in batch_results)
    # Статус batch-лога: Success строго если ВСЕ пары задача×модель решены
    # (включая прерванные/частичные прогоны — они всегда Error) и ни один
    # model-цикл не упал с исключением.
    solved_pairs = sum(1 for r in batch_results if r.get("verdict") == _VERDICT_SOLVED)
    all_solved_batch = (
        bool(batch_results) and solved_pairs == len(batch_results)
        and not model_loop_errors
        and not pair_error_entries
    )
    # Сводный ответ для журнала: per-model вердикты + ошибки (до 5000 символов).
    batch_summary_parts = []
    for r in batch_results:
        verdict = r.get("verdict") or "failed"
        model_title = r.get("model_title") or r.get("model_key") or "?"
        task_name = r.get("task_name") or ""
        node_id = r.get("task_node_id") or ""
        dl_err = r.get("dl_error") or ""
        line = f"[{verdict}] {node_id} {task_name} — {model_title}"
        if dl_err:
            line += f" :: {dl_err[:200]}"
        batch_summary_parts.append(line)
    batch_response_text = "\n".join(batch_summary_parts)[:5000]
    batch_error_message = ""
    if not all_solved_batch:
        # Краткая причина: сколько пар решено; уникальные DL-ошибки в конце.
        if not batch_results:
            batch_error_message = "Ни одна пара задача×модель не была выполнена."
        elif not any_ok_batch:
            batch_error_message = "Все пары провалены. "
        else:
            batch_error_message = (
                f"Решено {solved_pairs} из {len(batch_results)} пар (задача×модель). "
            )
        unique_errs = []
        seen = set()
        for r in batch_results:
            dl_err = (r.get("dl_error") or "").split("\n")[0][:200]
            if dl_err and dl_err not in seen:
                seen.add(dl_err)
                unique_errs.append(dl_err)
        if unique_errs:
            batch_error_message += "Ошибки: " + " | ".join(unique_errs[:5])[:2000]
        else:
            batch_error_message = batch_error_message[:2000]
    if model_loop_errors:
        batch_error_message = (
            batch_error_message + (" " if batch_error_message else "")
            + "Модели, прерванные ошибкой цикла: "
            + ", ".join(
                "«%s»" % (e.get("model_title") or e.get("model_key") or "?")
                for e in model_loop_errors
            )
        )[:2000]
    if pair_error_entries:
        batch_error_message = (
            batch_error_message + (" " if batch_error_message else "")
            + "Пары со сбоем обработки (нет результата): "
            + str(sum(_to_int(e.get("pair_errors")) for e in pair_error_entries))
            + " — модели: "
            + ", ".join(
                "«%s»" % (e.get("model_title") or e.get("model_key") or "?")
                for e in pair_error_entries
            )
        )[:2000]
    if cancelled:
        batch_error_message = (batch_error_message + " Прервано пользователем.")[:2000]
    # Токены прогона в записи журнала: сумма по всем парам (ответ + промпт).
    # Раньше batch-записи оставались с tokens=0 — из-за этого ARM-прогоны
    # были не видны в учёте токенов (страница «Контроль токенов»).
    batch_tokens = sum(_to_int(r.get("tokens")) for r in batch_results)
    batch_prompt_tokens = sum(_to_int(r.get("tokens_prompt")) for r in batch_results)
    AIRequestLog.objects.filter(pk=log.pk).update(
        received_at=end_time,
        duration_seconds=(end_time - start_time).total_seconds(),
        status=AIRequestLog.STATUS_SUCCESS if all_solved_batch else AIRequestLog.STATUS_ERROR,
        response_text=batch_response_text,
        error_message=batch_error_message,
        tokens=batch_tokens,
        tokens_prompt=batch_prompt_tokens,
    )
    if cancelled:
        # Прогон уже переведён в STATUS_CANCELLED методом cancel_arm_run
        # (мгновенный flip). Не перетираем status/finished_at — только
        # сохраняем частичный report, чтобы он был виден на странице прогона.
        AIModelTestRun.objects.filter(
            pk=test_run.pk, status=AIModelTestRun.STATUS_CANCELLED
        ).update(report=report or {})
    else:
        AIModelTestRun.objects.filter(pk=test_run.pk).update(
            status=AIModelTestRun.STATUS_COMPLETED,
            finished_at=end_time,
            report=report or {},
            error_message="",
        )
    _update_job(run_id, status="cancelled" if cancelled else "completed", cancelled=cancelled)

    # Глобальная статистика моделей (селектор чата): инкремент по парам
    # этого прогона. Только вне _jobs_lock (нереентерабельный лок) и только
    # по флагу суперюзера; частичные (прерванные) результаты тоже считаются.
    # Отладка промтов статистику моделей не пишет: пары решались разными
    # версиями промпта (сравнение с обычным прогоном было бы нечестным).
    if record_stats and batch_results and not is_prompt_debug:
        from ai.services.model_stats import record_batch_solve_stats

        stats_results = batch_results
        if rerun:
            # Перезапуск: batch_results — ВСЕ строки прогона, а старые
            # решённые/проваленные пары уже посчитаны первым проходом.
            # Считаем только перезапущенные пары.
            rerun_keys = {
                (model_key, node_id)
                for node_id, keys in (rerun_pairs or {}).items()
                for model_key in keys
            }
            stats_results = [
                r for r in batch_results
                if (r.get("model_key"), r.get("task_node_id")) in rerun_keys
            ]
        record_batch_solve_stats(stats_results)


def _sort_results_fresh_first(results):
    """Свежие пары — сверху: перезапущенная/пересчитанная пара видна первой.

    Ключ свежести — ``updated_ts`` (epoch-секунды): у строк из БД это
    ``AIModelTestResult.updated_at`` (обновляется при каждом
    ``update_or_create``, т.е. и при повторе пары), у живых элементов
    прогресса — время записи пары. При равенстве времени — выше более новый
    ``result_id`` (pk). Порядок списка результатов влияет на рендер таблицы
    (клиент группирует по моделям, внутри группы — порядок массива).
    """
    def _key(item):
        try:
            ts = float(item.get("updated_ts") or 0.0)
        except (TypeError, ValueError):
            ts = 0.0
        try:
            rid = int(item.get("result_id") or 0)
        except (TypeError, ValueError):
            rid = 0
        return (-ts, -rid)

    return sorted(results or [], key=_key)


def _light_batch_result_item(item):
    """Легковесная копия batch-результата без тяжёлого тела (lazy_body=True).

    Полный ответ модели / код / DL-комментарии / данные проваленных тестов не
    идут в снапшот страницы и поллинга: большой прогон — это десятки мегабайт
    текста. Тело подтягивается отдельно через /arm/solve/result/<id>/body/ при
    раскрытии строки (см. _ai_batch_results.html). Метаданные
    (верdict/время/токены/тема) остаются — по ним строится таблица и отчёт.
    """
    light = {
        k: v for k, v in item.items()
        if k not in _BATCH_LAZY_BODY_KEYS
    }
    light["lazy_body"] = True
    # Флаг для рендерера: у строки есть блок «Отладка промпта» (сам payload
    # подтягивается body-эндпоинтом при раскрытии). Компактная сводка нужна,
    # чтобы поллинг заметил появление/смену блока (коммит, проверка) и
    # перерисовал карточку, не таская текст попыток.
    light["has_prompt_debug"] = bool(item.get("prompt_debug"))
    light["prompt_debug_state"] = _prompt_debug_payload_state(item.get("prompt_debug"))
    return light


def _batch_results_from_db(test_run, light=False):
    """Rebuild batch result items from persisted AIModelTestResult rows.

    light=True — только метаданные (без raw_response/code/short_response/
    dl_comment/dl_error, флаг lazy_body=True): страница /arm/solve/ и поллинг
    не должны таскать мегабайты текста; тело результата грузится по AJAX при
    раскрытии строки. Полный вариант — для XLSX-экспорта и body-эндпоинта.
    """
    if light:
        results = []
        # dl_test_data в снапшот НЕ тянем: это JSON-поле с входными/эталонными
        # данными проваленного теста, самое тяжёлое в строке. Наружу нужно
        # только «есть ли данные» — считаем длину на стороне БД (индекс
        # (run, -updated_at, -pk) отдаёт строки без чтения TOAST-поля).
        rows = test_run.results.annotate(
            dl_test_data_len=Coalesce(Length("dl_test_data"), Value(0)),
        ).values(
            "pk", "model_key", "model_title", "duration_seconds", "tokens",
            "tokens_prompt", "status", "verdict", "failure_reason",
            "dl_queue_id", "dl_file_name", "dl_test_data_len", "dl_comment",
            "file_extension_snapshot", "delta_id", "delta_name",
            "topic_name_snapshot", "topic_id_snapshot", "prog_lang_snapshot",
            "truncated", "prompt_id", "prompt_name", "prompt_debug",
            "updated_at",
            "task__node_id", "task__name", "task__file_extension",
            "task__tree_path",
        ).order_by("-updated_at", "-pk")
        for r in rows:
            results.append({
                "result_id": r["pk"],
                "task_node_id": r["task__node_id"] if r["task__node_id"] is not None else "",
                "task_name": r["task__name"] or "",
                "dl_url": dl_task_url(r["task__node_id"], test_run.course_id),
                "model_key": r["model_key"],
                "model_title": r["model_title"],
                "duration": r["duration_seconds"] or 0.0,
                "tokens": r["tokens"] or 0,
                "tokens_prompt": r["tokens_prompt"] or 0,
                "status": r["status"],
                "verdict": r["verdict"] or _VERDICT_FAILED,
                "failure_reason": r["failure_reason"] or "",
                "failure_reason_label": AIModelTestResult.FAILURE_REASON_LABELS.get(
                    r["failure_reason"] or "", ""
                ),
                "truncated": bool(r["truncated"]),
                "dl_queue_id": r["dl_queue_id"] or 0,
                "dl_file_name": r["dl_file_name"] or "",
                # Номер проваленного теста — из вердикта DL (сам комментарий в
                # лёгкий снапшот не берём — он грузится с телом результата).
                "dl_test_number": _dl_failed_test_number(r["dl_comment"] or ""),
                # Данные проваленного теста грузятся вместе с телом (body-эндпоинт).
                "has_test_data": bool(r["dl_test_data_len"]),
                "delta_id": r["delta_id"] or 0,
                "delta_name": r["delta_name"] or "",
                "file_extension": r["file_extension_snapshot"] or (r["task__file_extension"] or ""),
                "topic_name": r["topic_name_snapshot"],
                "topic_id": r["topic_id_snapshot"],
                "prog_lang_name": r["prog_lang_snapshot"],
                "prompt_id": r["prompt_id"],
                "prompt_name": r["prompt_name"] or "",
                "tree_path": r["task__tree_path"] or "",
                "updated_ts": r["updated_at"].timestamp() if r["updated_at"] else 0.0,
                "lazy_body": True,
                # Payload отладки не тянем — флаг и компактная сводка
                # (сам текст попыток — по AJAX вместе с телом).
                "has_prompt_debug": bool(r["prompt_debug"]),
                "prompt_debug_state": _prompt_debug_payload_state(r["prompt_debug"]),
            })
        return results
    results = []
    for r in test_run.results.select_related("task").order_by("-updated_at", "-pk"):
        node_id = r.task.node_id if r.task else ""
        task_name = r.task.name if r.task else ""
        results.append({
            "result_id": r.pk,
            "task_node_id": node_id,
            "task_name": task_name,
            "dl_url": dl_task_url(r.task.node_id, test_run.course_id) if r.task else None,
            "model_key": r.model_key,
            "model_title": r.model_title,
            "duration": r.duration_seconds or 0.0,
            "tokens": r.tokens or 0,
            "tokens_prompt": r.tokens_prompt or 0,
            "short_response": r.short_response,
            "status": r.status,
            "verdict": r.verdict or _VERDICT_FAILED,
            "failure_reason": r.failure_reason or "",
            "failure_reason_label": AIModelTestResult.FAILURE_REASON_LABELS.get(
                r.failure_reason or "", ""
            ),
            "truncated": bool(r.truncated),
            "raw_response": r.raw_response,
            "code": r.code or "",
            "dl_comment": r.dl_comment or "",
            "dl_error": r.dl_error or "",
            "dl_queue_id": r.dl_queue_id or 0,
            "dl_file_name": r.dl_file_name or "",
            "dl_test_number": _dl_failed_test_number(r.dl_comment or ""),
            "dl_test_data": parse_dl_test_data(r.dl_test_data),
            "delta_id": r.delta_id or 0,
            "delta_name": r.delta_name or "",
            "file_extension": r.file_extension_snapshot or (r.task.file_extension if r.task else ""),
            "topic_name": r.topic_name_snapshot,
            "topic_id": r.topic_id_snapshot,
            "prog_lang_name": r.prog_lang_snapshot,
            "prompt_id": r.prompt_id,
            "prompt_name": r.prompt_name or "",
            "prompt_debug": r.prompt_debug or {},
            "tree_path": (r.task.tree_path if r.task else "") or "",
            "updated_ts": r.updated_at.timestamp() if r.updated_at else 0.0,
        })
    return results


def _make_batch_job(
    *, run_id, user_id, run_type, prompt_attempts, ordered_models, total_pairs,
    run_name, topic_id, topic_name, run_params, now_ts, executor="inline",
):
    """Живой job-словарь batch-прогона (общий для web и worker)."""
    return {
        "run_id": run_id,
        "user_id": user_id,
        "run_type": run_type,
        "prompt_attempts": int(prompt_attempts or 0),
        "status": "running",
        "error_message": "",
        "cancel_requested": False,
        "cancelled": False,
        "pause_requested": False,
        "paused": False,
        "executor": executor,
        "total_models": len(ordered_models),
        "total_pairs": total_pairs,
        "completed_pairs": 0,
        "completed_models": 0,
        "current_model_key": ordered_models[0]["key"] if ordered_models else "",
        "current_model_title": ordered_models[0]["title"] if ordered_models else "",
        "current_task_node_id": "",
        "current_task_name": "",
        "model_progress": [],
        "results": [],
        "report": None,
        "log_lines": [],
        "run_name": (run_name or "").strip(),
        "topic_id": topic_id,
        "topic_name": (topic_name or "").strip(),
        "run_params": run_params,
        "created_at_ts": now_ts,
        "updated_at_ts": now_ts,
    }


def start_batch_solve_run(node_ids, model_keys, user_id, session_id, *, ui_language="Русский", dl_test=True, prompt_id=None, course_id=None, solve_file_extension="", solve_prog_lang_name="", programming_language_id=None, programming_language_name="", prompt_name="", topic_id=None, topic_name="", record_stats=False, run_name="", save_solutions=False, delta="", file_name="", run_type=AIModelTestRun.RUN_TYPE_BATCH, prompt_attempts=0, executor="auto", use_solution_examples=True):
    """Запускает batch-solve ARM: задачи из DL дерева × модели в фоновом потоке.

    ``run_type`` — ``batch`` (пакетное решение) или ``prompt_debug`` (отладка
    промтов: при провале DL модель-редактор дописывает промпт и задача
    решается заново, ``prompt_attempts`` — лимит попыток на пару, включая
    первую); у prompt_debug в конце идёт проверочный проход всех пар.


    Принимает node_ids — список DL node ID (из дерева задач dl.gsu.by).
    Возвращает (run_id, error_message).
    dl_test=True — отправка кода на dl.gsu.by для реальной проверки.
    solve_file_extension — расширение, выбранное пользователем для DL-тестирования
        (перекрывает task.file_extension; пусто → браться из задачи).
    solve_prog_lang_name — название языка для промпта под выбранным расширением.
    run_name — необязательное ручное название прогона (задаётся только при
        запуске; сохраняется в AIModelTestRun.run_name).
    delta — тестирующая машина (Дельта): ID или ТОЧНОЕ название (контракт DL
        v1.4.2, SendSolutionRequest.delta). Пусто — машину назначает DL.
    file_name — имя временного файла решения (контракт DL v1.4.2,
        SendSolutionRequest.fileName); пусто — DL назовёт файл сам.
    """
    handlers = get_runtime_model_handlers()
    # В solve допущены Web_*, Ollama_* и OR_* (OpenRouter — ради статистики;
    # его max_tokens=8000 может обрезать длинный код, это ожидаемо). Groq
    # отрезается — дневные лимиты.
    if model_keys:
        valid_model_keys = [k for k in model_keys if k in handlers and is_arm_solve_model(k)]
    else:
        valid_model_keys = [k for k in handlers.keys() if is_arm_solve_model(k)]
    if not valid_model_keys:
        return None, "Нет доступных моделей для solve (Web/Ollama/OpenRouter). Обновите состояние моделей и попробуйте снова."

    if not node_ids:
        return None, "Не выбрано ни одной задачи из дерева DL."
    if not session_id:
        return None, "Нет DLSID — требуется авторизация на dl.gsu.by."

    ordered_models = [
        {"key": k, "title": handlers[k]["title"], "handler": handlers[k]["handler"]}
        for k in valid_model_keys
    ]

    # Снимок параметров формы запуска — один раз, на старте (без обновлений в
    # середине прогона). Хранится в AIModelTestRun.run_params и в живом job для
    # восстановления формы при возврате на /arm/solve/?run_id=.
    run_params = {
        "node_ids": [int(n) for n in node_ids],
        "model_keys": [m["key"] for m in ordered_models],
        "file_extension": solve_file_extension or "",
        "prompt_id": (str(prompt_id) if prompt_id is not None else ""),
        "dl_test": bool(dl_test),
        "ui_language": ui_language,
        "course_id": course_id,
        "language_id": programming_language_id,
        "topic_id": topic_id,
        "record_stats": bool(record_stats),
        "save_solutions": bool(save_solutions),
        "use_solution_examples": bool(use_solution_examples),
        "run_name": (run_name or "").strip(),
        "delta": (delta or "").strip(),
        "file_name": (file_name or "").strip(),
        "run_type": run_type,
        "prompt_attempts": int(prompt_attempts or 0) if run_type == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG else 0,
    }

    run_id = uuid.uuid4().hex
    now_ts = time.time()
    total_pairs = len(node_ids) * len(ordered_models)
    payload = {
        # run_id обязателен: web только ставит задание в очередь, а worker
        # восстанавливает по нему AIModelTestRun/heartbeat (_execute читает
        # payload["run_id"]). Без него задание падало KeyError'ом.
        "run_id": run_id,
        "node_ids": [int(n) for n in node_ids],
        "model_keys": [m["key"] for m in ordered_models],
        "user_id": user_id,
        "session_id": session_id,
        "ui_language": ui_language,
        "dl_test": bool(dl_test),
        "prompt_id": prompt_id,
        "course_id": course_id,
        "solve_file_extension": solve_file_extension,
        "solve_prog_lang_name": solve_prog_lang_name,
        "programming_language_id": programming_language_id,
        "programming_language_name": programming_language_name,
        "prompt_name": prompt_name,
        "topic_id": topic_id,
        "topic_name": topic_name,
        "run_params": run_params,
        "record_stats": bool(record_stats),
        "run_name": (run_name or "").strip(),
        "save_solutions": bool(save_solutions),
        "use_solution_examples": bool(use_solution_examples),
        "delta": (delta or "").strip(),
        "file_name": (file_name or "").strip(),
        "run_type": run_type,
        "prompt_attempts": int(prompt_attempts or 0),
    }

    requested_executor = (executor or "auto").strip().lower()
    if requested_executor not in ("auto", "inline", "worker"):
        requested_executor = "auto"
    if requested_executor == "auto":
        worker_enabled = (
            os.getenv("AI_ARM_WORKER", "").strip().lower()
            in {"1", "true", "yes", "on"}
        )
        if worker_enabled:
            from ai.services.job_queue import worker_alive

            requested_executor = "worker" if worker_alive("arm") else "inline"
        else:
            requested_executor = "inline"

    if requested_executor == "worker":
        from ai.services.job_queue import enqueue

        user, _username, _external_id, _full_name = _resolve_user(user_id)
        run_message = (
            f"Prompt debug: {len(node_ids)} задач × {len(ordered_models)} моделей, "
            f"попыток на пару: {prompt_attempts}"
            if run_type == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG
            else f"Batch solve: {len(node_ids)} задач × {len(ordered_models)} моделей"
        )
        AIModelTestRun.objects.update_or_create(
            run_id=run_id,
            defaults={
                "run_type": run_type,
                "user": user,
                "status": AIModelTestRun.STATUS_RUNNING,
                "started_at": timezone.now(),
                "message": run_message,
                "total_models": len(ordered_models),
                "programming_language_id": programming_language_id,
                "programming_language_name": programming_language_name or "",
                "topic_id": topic_id,
                "topic_name": topic_name or "",
                "prompt_id": prompt_id,
                "prompt_name": prompt_name or "",
                "course_id": course_id or None,
                "run_params": run_params or {},
                "run_name": (run_name or "")[:255],
                "executor": AIModelTestRun.EXECUTOR_WORKER,
                "heartbeat_at": timezone.now(),
                "progress_total": total_pairs,
            },
        )
        if enqueue(payload, queue="arm"):
            return run_id, ""
        # Redis недоступен — выполняем inline, не оставляем run в очереди.
        AIModelTestRun.objects.filter(run_id=run_id).update(
            executor=AIModelTestRun.EXECUTOR_INLINE,
        )

    job = _make_batch_job(
        run_id=run_id, user_id=user_id, run_type=run_type,
        prompt_attempts=prompt_attempts, ordered_models=ordered_models,
        total_pairs=total_pairs, run_name=run_name, topic_id=topic_id,
        topic_name=topic_name, run_params=run_params, now_ts=now_ts,
        executor=AIModelTestRun.EXECUTOR_INLINE,
    )
    with _jobs_lock:
        _prune_old_jobs(now_ts)
        _jobs[run_id] = job

    worker = threading.Thread(
        target=_run_batch_job_worker,
        args=(run_id, node_ids, ordered_models, user_id, session_id),
        kwargs={key: value for key, value in payload.items() if key not in (
            # run_id/node_ids/model_keys/user_id/session_id переданы позиционно.
            "run_id", "node_ids", "model_keys", "user_id", "session_id",
        )},
        name=f"arm-batch-run-{run_id[:8]}",
        daemon=True,
    )
    worker.start()
    return run_id, ""


def collect_unsolved_pairs(test_run):
    """Нерешённые пары прогона для попарного перезапуска.

    Возвращает (node_ids, pairs_map), где pairs_map — node_id → set(model_key)
    по строкам AIModelTestResult с вердиктом не «решено» (failed после
    DL-теста или вообще не тестились). Ровно эти пары перезапускает
    start_batch_rerun_pairs; результаты вливаются в тот же прогон через
    update_or_create в `_run_batch_job_worker`.
    """
    node_ids = []
    pairs_map: dict = {}
    rows = (
        AIModelTestResult.objects.select_related("task")
        .filter(run=test_run)
        .exclude(verdict=_VERDICT_SOLVED)
        .values_list("task__node_id", "model_key")
    )
    for node_id, model_key in rows:
        if not node_id or not model_key:
            continue
        if node_id not in pairs_map:
            pairs_map[node_id] = set()
            node_ids.append(node_id)
        pairs_map[node_id].add(model_key)
    return node_ids, pairs_map


def start_batch_rerun_pairs(run_id, user_id, session_id):
    """Перезапуск нерешённых пар (задача × модель) со слиянием в тот же прогон.

    Берёт из БД пары с вердиктом не «решено» и запускает для них модели заново.
    Каждая пара через update_or_create обновляет строку исходного прогона,
    отчёт в конце пересобирается из всех строк (40 реш / 13 не реш → 50 / 3).
    Триггер — кнопка «Перезапустить нерешённые пары» на странице прогона.
    Возвращает (run_id | None, error_message, dropped_models).
    """
    if not run_id:
        return None, "Не передан run_id прогона", []
    if not session_id:
        return None, "Нет DLSID — требуется авторизация на dl.gsu.by.", []

    try:
        test_run = AIModelTestRun.objects.get(run_id=run_id)
    except AIModelTestRun.DoesNotExist:
        return None, "Прогон не найден", []

    if test_run.run_type == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG:
        # Перезапуск нерешённых пар правил бы промпты без проверочного прохода
        # и без лимита попыток — для отладки это другой сценарий.
        return None, (
            "Перезапуск нерешённых пар недоступен для отладки промтов — "
            "запустите прогон заново из формы"
        ), []

    if test_run.status in (
        AIModelTestRun.STATUS_RUNNING,
        AIModelTestRun.STATUS_PAUSED,
    ):
        return None, "Прогон ещё выполняется (или на паузе) — дождитесь окончания", []
    with _jobs_lock:
        job = _jobs.get(run_id)
        if job and job.get("status") in ("running", "paused"):
            return None, "Прогон ещё выполняется (или на паузе) — дождитесь окончания", []

    node_ids, rerun_pairs = collect_unsolved_pairs(test_run)
    if not rerun_pairs:
        return None, "Все пары решены — перезапускать нечего", []

    # Модели перезапуска: только доступные сейчас (Web/Ollama/OpenRouter). Недоступные
    # отбрасываются и возвращаются списком (их пары остаются нерешёнными).
    wanted_models = {k for keys in rerun_pairs.values() for k in keys}
    handlers = get_runtime_model_handlers()
    ordered_models = [
        {"key": key, "title": handlers[key]["title"], "handler": handlers[key]["handler"]}
        for key in handlers
        if key in wanted_models and is_arm_solve_model(key)
    ]
    dropped_models = sorted(wanted_models - {m["key"] for m in ordered_models})
    if not ordered_models:
        return (None, "Нет доступных моделей для перезапуска (Web/Ollama/OpenRouter): "
                + ", ".join(dropped_models), dropped_models)

    # Пары, чья модель unavailable, вылетают целиком.
    valid_keys = {m["key"] for m in ordered_models}
    rerun_pairs = {
        node_id: keys & valid_keys
        for node_id, keys in rerun_pairs.items()
        if keys & valid_keys
    }
    node_ids = [node_id for node_id in node_ids if node_id in rerun_pairs]
    pair_count = sum(len(keys) for keys in rerun_pairs.values())
    if not rerun_pairs or not node_ids:
        return (None, "Нет перезапускаемых пар: модели недоступны ("
                + ", ".join(dropped_models) + ")", dropped_models)

    # Параметры формы — из снимка запуска; run_name перезапуска помечается,
    # чтобы различать проходы в «Процессах» (в БД run_name не трогаем).
    form_params = dict(test_run.run_params or {})
    base_name = form_params.get("run_name") or test_run.run_name or ""
    rerun_run_name = (base_name + " · перезапуск") if base_name else "Перезапуск нерешённых"

    now_ts = time.time()
    job = {
        "run_id": run_id,
        "user_id": user_id,
        "run_type": "batch",
        "rerun": True,
        "status": "running",
        "error_message": "",
        "cancel_requested": False,
        "cancelled": False,
        "pause_requested": False,
        "paused": False,
        "total_models": len(ordered_models),
        "total_pairs": pair_count,
        "completed_pairs": 0,
        "completed_models": 0,
        "current_model_key": ordered_models[0]["key"],
        "current_model_title": ordered_models[0]["title"],
        "current_task_node_id": "",
        "current_task_name": "",
        # Per-model прогресс заполняет воркер в _prepare_batch_run (здесь —
        # плейсхолдер, чтобы потребители снапшотов не увидели absent-ключ).
        "model_progress": [],
        "results": [],
        "report": None,
        "run_name": rerun_run_name,
        "run_params": form_params,
        "created_at_ts": now_ts,
        "updated_at_ts": now_ts,
    }
    with _jobs_lock:
        _prune_old_jobs(now_ts)
        _jobs[run_id] = job

    worker = threading.Thread(
        target=_run_batch_job_worker,
        args=(run_id, node_ids, ordered_models, user_id, session_id),
        kwargs={
            "ui_language": form_params.get("ui_language") or "Русский",
            "dl_test": bool(form_params.get("dl_test", True)),
            "prompt_id": form_params.get("prompt_id") or None,
            "course_id": form_params.get("course_id"),
            "solve_file_extension": form_params.get("file_extension") or "",
            # prog_lang_name: имя языка для проптомпта; при пустом снимке
            # выведется из расширения внутри воркера (EXTENSION_TO_LANG).
            "solve_prog_lang_name": "",
            "programming_language_id": form_params.get("language_id"),
            "programming_language_name": test_run.programming_language_name or "",
            "prompt_name": test_run.prompt_name or "",
            "topic_id": form_params.get("topic_id"),
            "topic_name": test_run.topic_name or "",
            "run_params": form_params,
            "record_stats": bool(form_params.get("record_stats")),
            "run_name": rerun_run_name,
            "save_solutions": bool(form_params.get("save_solutions")),
            # Перезапуск нерешённых пар сохраняет выбор оператора: брать ли
            # примеры решённых задач/опыт прогона в промпт.
            "use_solution_examples": bool(form_params.get("use_solution_examples", True)),
            # Машина проверки и имя файла — из снимка запуска: перезапуск
            # нерешённых пар идёт на той же Дельте, что и исходный прогон.
            "delta": form_params.get("delta") or "",
            "file_name": form_params.get("file_name") or "",
            "rerun": True,
            "rerun_pairs": rerun_pairs,
        },
        name=f"arm-batch-rerun-{run_id[:8]}",
        daemon=True,
    )
    worker.start()
    return run_id, "", dropped_models


def _snapshot_from_test_run(test_run, light_results=False):
    """Снапшот прогона из БД; light_results=True — без тяжёлого тела результатов
    (batch; см. get_arm_run_snapshot)."""
    is_batch = test_run.run_type in (
        AIModelTestRun.RUN_TYPE_BATCH, AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
    )
    status_map = {
        AIModelTestRun.STATUS_RUNNING: "running",
        AIModelTestRun.STATUS_PAUSED: "paused",
        AIModelTestRun.STATUS_COMPLETED: "completed",
        AIModelTestRun.STATUS_FAILED: "failed",
        AIModelTestRun.STATUS_CANCELLED: "cancelled",
    }
    current_key = ""
    current_title = ""
    current_task_node_id = ""
    current_task_name = ""
    model_progress = []
    with _jobs_lock:
        job = _jobs.get(test_run.run_id)
        if job:
            current_key = job.get("current_model_key", "")
            current_title = job.get("current_model_title", "")
            current_task_node_id = job.get("current_task_node_id", "")
            current_task_name = job.get("current_task_name", "")
            # Per-model прогресс — только из живого job (в БД его нет); при
            # пустом/завершённом прогоне остаётся пустым списком.
            model_progress = job.get("model_progress") or []
    # Worker-прогон: in-memory job живёт в другом процессе — прогресс из БД.
    if not current_key:
        current_key = test_run.current_model_key or ""
    if not current_task_name:
        current_task_name = test_run.current_task_name or ""

    if is_batch:
        results = _batch_results_from_db(test_run, light=light_results)
        report = _build_batch_report(
            results,
            run_topic_id=test_run.topic_id,
            run_topic_name=test_run.topic_name,
        )
        # Журнал прогона — из сохранённого отчёта.
        report = _attach_log_lines(report, (test_run.report or {}).get("log_lines"))
        # Карточка «Прогон» (время): из БД-прогона; для живого прогона
        # finished_at пуст — длительность считается до текущего момента.
        _attach_run_meta(
            report,
            test_run.started_at.timestamp() if test_run.started_at else None,
            test_run.finished_at.timestamp() if test_run.finished_at else None,
            # На паузе clock тоже тикает («Прогон» растёт со временем).
            now_ts=time.time() if test_run.status in (
                AIModelTestRun.STATUS_RUNNING,
                AIModelTestRun.STATUS_PAUSED,
            ) else None,
        )
        if test_run.run_type == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG:
            # У завершённого прогона цифры уже посчитаны по полным payload'ам
            # и лежат в сохранённом отчёте — берём их (в лёгком снапшоте
            # payload'ов нет, а ID промптов из строки не восстановить).
            # У живого/эвакуированного — считаем по строкам (промежуточно).
            saved_pd = (test_run.report or {}).get("prompt_debug")
            _attach_prompt_debug_report(report, results, stats=saved_pd or None)
        is_failed = test_run.status == AIModelTestRun.STATUS_FAILED
        total_pairs = (test_run.report or {}).get("total_pairs") if test_run.report else None
        completed_pairs = max(len(results), test_run.progress_done or 0)
        return {
            "run_id": test_run.run_id,
            "run_type": test_run.run_type,
            "status": status_map.get(test_run.status, test_run.status),
            "error_message": test_run.error_message or ("Batch solve завершился с ошибкой" if is_failed else ""),
            "run_name": test_run.run_name or (test_run.run_params or {}).get("run_name", ""),
            "total_models": test_run.total_models or 0,
            "total_pairs": test_run.progress_total or total_pairs or len(results),
            "completed_pairs": completed_pairs,
            "current_model_key": current_key,
            "current_model_title": current_title,
            "current_task_node_id": current_task_node_id,
            "current_task_name": current_task_name,
            "model_progress": model_progress,
            "results": results,
            "report": report,
            "run_params": test_run.run_params or {},
            "created_at_ts": test_run.started_at.timestamp() if test_run.started_at else 0.0,
            "updated_at_ts": (
                test_run.finished_at.timestamp() if test_run.finished_at
                else (test_run.heartbeat_at.timestamp() if test_run.heartbeat_at else 0.0)
            ),
        }

    results_qs = test_run.results.all().order_by("model_title")
    results = [
        {
            "model_key": r.model_key,
            "model_title": r.model_title,
            "duration": r.duration_seconds or 0.0,
            "tokens": r.tokens or 0,
            "short_response": r.short_response,
            "status": r.status,
            "raw_response": r.raw_response,
        }
        for r in results_qs
    ]
    report = _build_report(results)
    is_failed = test_run.status == AIModelTestRun.STATUS_FAILED
    return {
        "run_id": test_run.run_id,
        "run_type": "single",
        "status": status_map.get(test_run.status, test_run.status),
        "error_message": test_run.error_message or ("ARM процесс завершился с ошибкой" if is_failed else ""),
        "total_models": test_run.total_models or len(results),
        "completed_models": len(results),
        "current_model_key": current_key,
        "current_model_title": current_title,
        "results": results,
        "report": report,
        "run_params": test_run.run_params or {},
        "created_at_ts": test_run.started_at.timestamp() if test_run.started_at else 0.0,
        "updated_at_ts": test_run.finished_at.timestamp() if test_run.finished_at else 0.0,
    }


def _mark_orphaned_run_failed(test_run):
    """Помечает осиротевший RUNNING-прогон как FAILED (самоисцеление).

    Вызывается, когда in-memory job потерян (рестарт сервера/падение воркера),
    а в БД прогон ещё STATUS_RUNNING/STATUS_PAUSED — иначе фронтенд вечно
    видит «выполняется»/«пауза».
    Мутирует и экземпляр, и строку БД (с защитой по статусу, чтобы не затереть
    уже завершённый прогон при гонке).
    """
    now = timezone.now()
    AIModelTestRun.objects.filter(
        pk=test_run.pk,
        status__in=(AIModelTestRun.STATUS_RUNNING, AIModelTestRun.STATUS_PAUSED),
    ).update(
        status=AIModelTestRun.STATUS_FAILED,
        finished_at=now,
        error_message="Процесс потерян (перезапуск сервера)",
    )
    test_run.status = AIModelTestRun.STATUS_FAILED
    test_run.finished_at = now
    test_run.error_message = "Процесс потерян (перезапуск сервера)"
    return test_run


def reap_lost_worker_runs(queue: str = "arm", older_than_seconds: int = 900) -> int:
    """Пометить worker-прогоны, которых уже нет в очереди и нет heartbeat.

    При пересоздании контейнера задание может потеряться между Redis и БД:
    ``status=running`` висит вечно, пока пользователь не откроет страницу
    прогона. Вызывается при старте ARM-воркера после ``requeue_processing``.
    """
    from ai.services.job_queue import queued_ids

    cutoff = timezone.now() - timedelta(seconds=max(60, int(older_than_seconds)))
    stale = (
        AIModelTestRun.objects
        .filter(
            status=AIModelTestRun.STATUS_RUNNING,
            executor=AIModelTestRun.EXECUTOR_WORKER,
        )
        .filter(
            Q(heartbeat_at__lt=cutoff)
            | Q(heartbeat_at__isnull=True, started_at__lt=cutoff)
        )
        .values_list("run_id", flat=True)
    )
    queued = queued_ids(queue)
    if queued is None:
        # Redis недоступен — не рискуем помечать живые прогоны потерянными.
        return 0
    lost = [run_id for run_id in stale if run_id not in queued]
    if not lost:
        return 0
    updated = AIModelTestRun.objects.filter(
        run_id__in=lost, status=AIModelTestRun.STATUS_RUNNING,
    ).update(
        status=AIModelTestRun.STATUS_FAILED,
        finished_at=timezone.now(),
        error_message="Процесс потерян (worker перезапущен)",
    )
    if updated:
        logger.warning("ARM worker: помечено потерянных прогонов: %s", updated)
    return updated


def get_latest_batch_run_snapshot(user_id, light_results=False,
                                  run_type=AIModelTestRun.RUN_TYPE_BATCH):
    """Снапшот последнего batch-прогона пользователя (для /arm/solve/ без run_id).

    Страница «Пакетное решение» показывает таблицу предыдущего запуска, когда
    открыта без ``?run_id=``. Источник истины — БД (AIModelTestRun); живой job
    берётся через обычный get_arm_run_snapshot. Возвращает None, если у
    пользователя ещё не было batch-прогонов. ``run_type`` выбирает страницу:
    пакетное решение и «Отладка промтов» показывают каждая свои прогоны.
    """
    if not user_id:
        return None
    last = (
        AIModelTestRun.objects.filter(run_type=run_type, user_id=user_id)
        .order_by("-started_at", "-id")
        .first()
    )
    if last is None:
        return None
    return get_arm_run_snapshot(last.run_id, light_results=light_results)


def _rerun_snapshot(rerun_job, live_items, light_results):
    """Снапшот попарного перезапуска: результаты — ВСЕ строки прогона.

    В in-memory job перезапуска лежат только перезапущенные пары, а UI должен
    видеть весь прогон: старые строки из БД + свежие живые поверх (по ключу
    (model_key, task_node_id)). Сводка строится по merged-строкам и обновляется
    по мере прохождения перезапуска; в конце воркер финализирует её из полных
    БД-строк.
    """
    try:
        test_run = AIModelTestRun.objects.get(run_id=rerun_job.get("run_id"))
    except AIModelTestRun.DoesNotExist:
        snapshot = dict(rerun_job)
        snapshot["results"] = _sort_results_fresh_first(list(live_items))
        return snapshot
    live_index = {
        (r.get("model_key"), r.get("task_node_id")): r for r in live_items
    }
    results = [
        live_index.get((row.get("model_key"), row.get("task_node_id")), row)
        for row in _batch_results_from_db(test_run, light=light_results)
    ]
    results = _sort_results_fresh_first(results)
    snapshot = dict(rerun_job)
    snapshot["results"] = results
    snapshot["report"] = _attach_log_lines(
        _build_batch_report(
            results,
            run_topic_id=test_run.topic_id,
            run_topic_name=test_run.topic_name,
        ),
        (test_run.report or {}).get("log_lines"),
    )
    _attach_run_meta(
        snapshot["report"],
        test_run.started_at.timestamp() if test_run.started_at else None,
        test_run.finished_at.timestamp() if test_run.finished_at else None,
        now_ts=time.time() if test_run.status == AIModelTestRun.STATUS_RUNNING else None,
    )
    return snapshot


def get_arm_run_snapshot(run_id, light_results=False):
    """Возвращает снимок состояния ARM-прогона по run_id.

    Сначала ищет in-memory job (живой прогресс), затем — в БД (AIModelTestRun).
    Возвращает None, если прогон не найден.

    light_results=True — batch-результаты без тяжёлого тела (raw_response/code/
    short_response/dl_comment/dl_error, флаг lazy_body=True): для страницы
    /arm/solve/ и поллинга статуса. Полный вариант — по умолчанию (XLSX-экспорт
    и body-эндпоинт тянут текст из БД напрямую).
    """
    if not run_id:
        return None

    # Live in-memory job takes precedence while the run is in flight.
    rerun_job = None
    live_items = []
    with _jobs_lock:
        job = _jobs.get(run_id)
        if job and job.get("rerun"):
            # Перезапуск: job["results"] содержит только перезапущенные пары —
            # забираем копию прогресса под локом, merge с БД делаем вне лока.
            rerun_job = dict(job)
            live_items = [
                _light_batch_result_item(item) if light_results else item
                for item in job.get("results") or []
            ]
        elif job:
            interim_report = None
            if job.get("status") in ("running", "paused"):
                interim_report = _interim_live_report(job)
            if light_results:
                # Лёгкий снапшот БЕЗ deepcopy: строки иммутабельны, вложенные
                # report/run_params воркер заменяет целиком (не мутирует в
                # месте), а results уходит новой список лёгких словарей —
                # согласованность обеспечена замком, а не обходом десятков
                # мегабайт текста на каждый поллинг.
                snapshot = dict(job)
                snapshot["results"] = _sort_results_fresh_first([
                    _light_batch_result_item(item)
                    for item in job.get("results") or []
                ])
                if interim_report is not None and snapshot.get("report") is None:
                    snapshot["report"] = interim_report
                return snapshot
            snapshot = copy.deepcopy(job)
            snapshot["results"] = _sort_results_fresh_first(snapshot.get("results") or [])
            if interim_report is not None and snapshot.get("report") is None:
                snapshot["report"] = interim_report
            return snapshot
    if rerun_job is not None:
        return _rerun_snapshot(rerun_job, live_items, light_results)

    # Source of truth for completed/evicted runs: the database.
    try:
        test_run = AIModelTestRun.objects.get(run_id=run_id)
    except AIModelTestRun.DoesNotExist:
        return None
    # In-memory job нет, а прогон ещё RUNNING — осиротевший (рестарт/падение
    # воркера). Самоисцеление: помечаем FAILED, чтобы фронтенд вышел из
    # «выполняется» и кнопка/спиннер сбросились.
    # Осиротевшим считаем только RUNNING: PAUSED — это осознанное состояние
    # пользователя, фронтенд должен видеть «пауза» (старое поведение).
    if test_run.status == AIModelTestRun.STATUS_RUNNING:
        if test_run.executor == AIModelTestRun.EXECUTOR_WORKER:
            beat = test_run.heartbeat_at or test_run.started_at
            age = (timezone.now() - beat).total_seconds() if beat else 0
            if age > 900:
                test_run = _mark_orphaned_run_failed(test_run)
        else:
            test_run = _mark_orphaned_run_failed(test_run)
    return _snapshot_from_test_run(test_run, light_results=light_results)


def list_user_runs(user_id, since_ts=0.0):
    """Краткие сводки прогонов ARM (single + batch) одного пользователя.

    Для личного меню «мои процессы» в шапке админки (active_runs.py):
    running-прогоны — всегда; завершённые — только обновлённые не раньше
    ``since_ts`` (окно «только что завершился» для уведомления на фронте).
    """
    runs = []
    with _jobs_lock:
        for job in _jobs.values():
            if job.get("user_id") != user_id:
                continue
            status = job.get("status", "")
            if status != "running" and float(job.get("updated_at_ts") or 0.0) < since_ts:
                continue
            job_run_type = job.get("run_type") or "single"
            is_batch = job_run_type in (
                AIModelTestRun.RUN_TYPE_BATCH, AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
            )
            if is_batch:
                completed = job.get("completed_pairs", 0)
                total = job.get("total_pairs", 0)
                current = job.get("current_task_name", "")
            else:
                completed = job.get("completed_models", 0)
                total = job.get("total_models", 0)
                current = job.get("current_model_title", "")
            runs.append({
                "run_id": job.get("run_id", ""),
                "run_type": job_run_type,
                # У single-прогонов нет своей страницы (старый ARM-скрипт
                # «В чём ошибка» удалён, новый пока не сделан) — исторические
                # запуски просто не ссылаются никуда.
                "page_url": (
                    "/ai/admin/arm/prompt-debug/"
                    if job_run_type == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG
                    else "/ai/admin/arm/solve/" if is_batch else ""
                ),
                "name": job.get("run_name", ""),
                "status": status,
                "completed": completed,
                "total": total,
                "current": current,
                "created_at_ts": float(job.get("created_at_ts") or 0.0),
                "updated_at_ts": float(job.get("updated_at_ts") or 0.0),
            })

    # Worker-прогоны живут в БД: в web нет их in-memory job.
    seen = {item["run_id"] for item in runs}
    for run in (
        AIModelTestRun.objects.filter(
            user_id=user_id,
            executor=AIModelTestRun.EXECUTOR_WORKER,
            status__in=(AIModelTestRun.STATUS_RUNNING, AIModelTestRun.STATUS_PAUSED),
        )
        .order_by("-started_at")[:20]
    ):
        if run.run_id in seen:
            continue
        is_batch = run.run_type in (
            AIModelTestRun.RUN_TYPE_BATCH, AIModelTestRun.RUN_TYPE_PROMPT_DEBUG,
        )
        runs.append({
            "run_id": run.run_id,
            "run_type": run.run_type,
            "page_url": (
                "/ai/admin/arm/prompt-debug/"
                if run.run_type == AIModelTestRun.RUN_TYPE_PROMPT_DEBUG
                else "/ai/admin/arm/solve/" if is_batch else ""
            ),
            "name": run.run_name or "",
            "status": run.status,
            "completed": run.progress_done or 0,
            "total": run.progress_total or 0,
            "current": run.current_task_name or "",
            "created_at_ts": run.started_at.timestamp() if run.started_at else 0.0,
            "updated_at_ts": (
                run.heartbeat_at.timestamp() if run.heartbeat_at
                else (run.started_at.timestamp() if run.started_at else 0.0)
            ),
        })
    return runs