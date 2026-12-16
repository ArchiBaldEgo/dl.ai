---
name: dlai-code-map
description: Карта проекта dlai — где живёт логика: модули, канонические владельцы, runners, пулы. Загружай при работе в незнакомой области или перед поиском кода.
---

# Карта проекта dlai

## Канонические владельцы (DRY)

Import, don't copy. Канонические владельцы:

- grading/answer comparison → `ai/grading.py` (deterministic difflib, no LLM-judge);
- каталог кодов ошибок «В чём ошибка?» и суффикс `КОДЫ:` →
  `ai/services/find_error_catalog.py`; парсинг/сравнение кодов → `ai/grading.py`;
- prompt visibility: all prompts visible READ-ONLY to every admin entrant (baseline
  `page.prompt_admin_all`); overwriting someone else's prompt is gated by
  `page.prompt_admin.edit_others` (`PromptAdmin._can_edit_prompt`). Chat-facing APIs
  (`get_problem_data`, `get_prompts`) list ALL prompts — preprompts are student content;
- DLSID session-id → `ai/http_utils.py::resolve_dl_session_id`;
- DL exception → JSON error → `ai/dl_api_client.py::dl_error_response`;
- extension → language → `ai/services/task_registry.py::EXTENSION_TO_LANG` (only copy;
  `.i86` и `.asm` = «Ассемблер i8086»);
- HTTP headers/Puppeteer-пул-протокол → `ai/model_clients/_base.py` (`bearer_headers`,
  `proxy_bypass_session`, `make_table_handlers`, `BotPoolClient`); `web_deepseek.py` /
  `web_kimi.py` — тонкие конфиги, новый web-пул = конфиг, не копия;
- поиск человека (id точно, в т.ч. `id_12345` / «Фамилия Имя» / «Имя
  Фамилия» / инициалы) → `ai/services/user_search.py` (+ changelist-миксин
  `ai/admin/search.py`);
- identity для `AIRequestLog` → `ai/services/auth.py::get_user_identity_for_log`
  (capability-метаданные Text/Vision/Reasoning живут в `registry.py`, НЕ в DB);
- DL verdict из комментария → `ai/dl_api_client.py::dl_verdict_from_comment`
  (fail-маркеры приоритетнее success; нераспознанное → failed);
- кэш решённых задач → `ai/services/solution_cache.py` (`TaskSolution`) —
  детальные правила записи/отдачи в gotchas-deep;
- входные/эталонные данные DL-тестов (нормализация `\r\n`, обрезка, разбор
  сохранённых снапшотов) → `ai/services/dl_test_data.py` (единственный владелец;
  ARM и «Реши задачу» импортируют оттуда);
- загрузка файлов в чат (текст/PDF/DOCX/XLSX → извлечённый текст для любой
  модели; картинки → байты через одноразовый токен кэша, только модели со
  зрением; строгая валидация magic/активного содержимого/zip-бомб) →
  `ai/services/file_upload.py`;
- доступ к личным AI-моделям (свои/shared/public, поиск получателя, правка
  доступа суперюзером) → `ai/services/user_models.py` + `ai/services/
  user_directory.py` (DL-id/ФИО); суперюзер видит провайдера и ID модели,
  но не endpoint'ы/ключи чужих моделей. Публикация «всем» — только после
  ручного одобрения суперюзером (`public_requested` → `is_public`);
  правка provider/model_id/base_url/ключа опубликованной модели снимает
  публикацию и требует новой заявки;
- авто-роль «Разработчик» при поручении таска (поиск исполнителя
  `tasks/users/search/`, зачисление при назначении, снятие после закрытия
  последнего активного таска) → `ai/services/task_developers.py`; маркер
  `AIDevTaskDeveloperGrant` отделяет авто-членство от ручного («Группы
  доступа»), ручное автоматика не снимает.
- сопоставление PR ↔ активный таск (GitHub-ник через `AuthorAlias.user`,
  точное название) → `ai/services/github_pr_tasks.py`; машинный эндпоинт
  `/ai/api/github/pr-verdict/` и workflows — `docs/github-automation.md`.

## Module map

- `views.py` — page views + API endpoints (`/ai/api/*` wired in `DjangoTest/urls.py`);
  `asset_view` (HTTP revalidation, dev-bypass гочхи), `_render_ai_page` (self-heals model
  availability через `trigger_model_health_refresh_async()`); wizard-конфиги страниц.
- `consumers.py` — Channels WS consumer (`/ai/chat/ws/<client_id>`, `routing.py`); thin
  orchestrator over `services/`; legacy aliases resolved in `ModelCaller`.
  «В чём ошибка?» (type=3): если задача решена на выбранном языке, принятый код
  из `TaskSolution` подмешивается как «Правильная программа» (эталон; страница
  шлёт `nodeId`); нет решения — модель опирается только на промпт
  (`FindErrorModeBuilder`).
- `models.py` — capability-метаданные не тут (см. registry).
- `serializers.py` / `i18n.py` — лёгкие сериализаторы + tri-язычный UI (RU/EN/FR).
- `middleware.py` — `ExternalAuthMiddleware` (DLSID → session cache `AI_AUTH_CACHE_TTL`,
  фолбэк на последний кэш при падении dl.gsu.by, 503 только без кэша и не optional path) +
  `CsrfSessionFallbackMiddleware`; реальная логика — `ai/external_auth.py` (переиспользуется
  WS-auth service).
- `http_utils.py` — `safe_relative_url` (open-redirect guard), `resolve_dl_session_id`.
- `dl_api_client.py` — DL REST client + flow «Тестирование» (`/ai/api/send-solution/`).
- `external_account.py` — создаёт/апдейтит Django users + `ExternalDLAccount`;
  зачисляет всех в `prompt_developer`; `auth_backends.py` — внешний admin backend.
- `throttling.py` — per-user rate limiting (120 WS / 200 HTTP per 60s; `AI_WS_RATE_LIMIT`,
  `AI_HTTP_RATE_LIMIT`, `AI_HTTP_POLL_RATE_LIMIT` — отдельный повышенный для polling-эндпоинтов).
- `admin/` — custom `ai_admin_site` at `/ai/admin/`; per-module views тут, core permission
  logic в `site.py`. Права страниц (baseline-модель), «Посмотреть как…», доска «Таски» —
  gotchas-deep.
- `test_console_runner.py` — runner тест-консоли (subprocess `manage.py test ai
  --settings=DjangoTest.test_settings`; логи в `BASE_DIR/logs/test_console/`). Log filenames
  validated `_LOG_FILENAME_RE` (path-traversal barrier).
- `model_clients/` — `registry.py` (id → handler/title/capabilities), `_base.py`
  (`BotPoolClient` — весь Puppeteer-пул-протокол), `web_deepseek.py`/`web_kimi.py` (тонкие
  конфиги), `config.py` (.env tokens/proxy), `exceptions.py` (`humanize_model_error`,
  `map_http_error`), `history.py` (`ConversationHistory`), провайдеры
  `groq.py`/`openrouter.py`/`sambanova.py`/`ollama.py`.
- `arm_runner.py` — async ARM runner; in-memory live job, DB (`AIModelTestRun`/`Result`)
  source of truth; батч-солв, перезапуски пар, карвер кода — gotchas-deep.
  Подписи модели (`Код:`, `**Код**:`, `Функция main():` и т. п.) вычищает
  `code_carver.strip_prose_heading_lines` (оба режима + финальный гейт всех языков).
  Чекбокс «учитывать решённые задачи» (`use_solution_examples`, batch-solve) —
  few-shot из `TaskSolution` + память прогона; снят → модель получает только
  промпт и условие (флаг в `run_params`, переживает перезапуск нерешённых пар).
- База ошибочных программ «В чём ошибка?» — `FindErrorCaseGroup` →
  `FindErrorCase` → `FindErrorCaseLabel` (`ai/models.py`), импорт из датасета
  `ai/management/commands/import_find_error_cases.py` (идемпотентный, cp1251-aware),
  админка `ai/admin/find_error_cases.py`; каталог кодов — единственный
  `ai/services/find_error_catalog.py`.
- Пакетный поиск ошибок (бывш. «Лаборатория промптов») — `ai/prompt_lab_runner.py` (`PromptLabRun`/`PromptLabResult`,
  ОДИН последовательный worker: detect → fix → DL; БД — source of truth, live-прогресс
  в `_LAB_JOBS`/полях run) + страница `ai/admin/prompt_lab.py`/
  `ai/templates/admin/ai/prompt_lab.html`; ZIP/DL-импорт — `ai/services/find_error_import.py`;
  промпт/разбор фиксера — `ai/services/find_error_repair.py`; метрики кодов —
  `ai/grading.py` (`parse_error_codes`/`compare_error_codes`/`aggregate_error_code_metrics`,
  детерминированно, без LLM-judge). Долгие прогоны уходят в Redis-очередь
  `ai/services/job_queue.py` и контейнер `prompt-lab-worker` (`manage.py
  run_prompt_lab_worker`); web только ставит задание и поллит прогресс из БД.
  В журнале прогон — ОДНА запись `AIRequestLog` (`mode=find_error_batch`,
  `lab_run_id`), а не запись на пару: строка `_ai_lab_row.html` + ленивая
  развёртка `_ai_lab_detail.html` (`prompt_lab/journal.js`) со сводкой по
  моделям и статистикой кодов ошибок (`report.models[].per_code`; missed =
  не найденные моделью коды), снапшот — `/ai/request_logs/<id>/lab-snapshot/`,
  живые счётчики — `/ai/request_logs/lab-counters/`.
- Журнал запросов — `ai/admin/request_logs.py` (`/ai/admin/ai/request_logs/`;
  `request_logs.html` скелет + партиал `request_logs_table.html`, AJAX меняет обёртку
  целиком; JS на делегировании).
- Онбординг-wizard — `ai/services/onboarding.py` + движок `static/admin/js/ai-wizard.js`;
  правило «каждый видел тур», бамп `WIZARD_VERSION` — gotchas-deep.
- Templates: `ai/templates/ai/` (юзер-страницы; шапка всех клиентских страниц —
  единый partial `_top_panel.html`, активный режим — контекст `active_page`),
  `ai/templates/admin/ai/` (админка); статик
  в `static/admin/js/`: `chat_template.js` (только чат), `decide_task.js`/`find_error.js`
  self-contained, `ai_processes.js` (меню «Процессы» через `admin/base_site.html`),
  `test_console.js`.
- Root-level: `WebPools/` (общий код обоих пулов: `sites/deepseek.js` :3000, `sites/kimi.js`
  :3001 с отдельным `KIMI_*` env; Kimi login сажается вручную в persistent Chrome profile —
  `WebKimi/seed.js`, НЕ ТРОГАТЬ), `test_arm_solve.py`,
  `health_check.sh` / `scripts/backup_runner.sh` (ops→Telegram bridge). `docs/` — вся
  документация: `DOCX.md`, `Документация для разработчика.md`, `dl-rest-api.md`
  (справка по DL API) + исходная OpenAPI-спека `dl-rest-api.json`. `bot/` —
  LEGACY, не референсится кодом.
