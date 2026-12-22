---
name: dlai-code-map
description: Карта проекта dlai — где живёт логика: модули, канонические владельцы, runners, пулы. Загружай при работе в незнакомой области или перед поиском кода.
---

# Карта проекта dlai

## Канонические владельцы (DRY)

Import, don't copy. Канонические владельцы:

- grading/answer comparison → `ai/services/grading.py` (deterministic difflib, no LLM-judge);
- каталог кодов ошибок «В чём ошибка?» и суффикс `КОДЫ:` →
  `ai/services/find_error_catalog.py`; парсинг/сравнение кодов → `ai/services/grading.py`;
- prompt visibility: all prompts visible READ-ONLY to every admin entrant (baseline
  `page.prompt_admin_all`); overwriting someone else's prompt is gated by
  `page.prompt_admin.edit_others` (`PromptAdmin._can_edit_prompt`). Chat-facing APIs
  (`get_problem_data`, `get_prompts`) list ALL prompts — preprompts are student content;
- DLSID session-id → `ai/core/http_utils.py::resolve_dl_session_id`;
- DL exception → JSON error → `ai/integrations/dl_api_client.py::dl_error_response`;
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
- DL verdict из комментария → `ai/integrations/dl_api_client.py::dl_verdict_from_comment`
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
  доступа»), ручное автоматика не снимает;
- сопоставление PR ↔ активный таск (GitHub-ник через `AuthorAlias.user`,
  точное название) → `ai/services/github_pr_tasks.py`; машинный эндпоинт
  `/ai/api/github/pr-verdict/` и workflows — `docs/github-automation.md`.

## Module map

### `ai/` — точки входа Django

- `ai/views.py` — page views (`chat_view`, `decide_task_view`, `find_error_view`,
  `my_models_view`, `docs`) + HTTP API/health/transcribe (`DjangoTest/urls.py`
  подключает `/ai/api/*`); `_render_ai_page` строит model selector и self-heal'ит
  availability через `trigger_model_health_refresh_async()`; `asset_view` — отдача
  `/ai/assets/` с HTTP revalidation; wizard-конфиги страниц.
- `ai/consumers.py` — Channels WS consumer (`/ai/chat/ws/<client_id>`, `ai/routing.py`);
  thin orchestrator over `services/`; legacy aliases resolved in `ModelCaller`.
  «В чём ошибка?» (type=3): если задача решена на выбранном языке, принятый код
  из `TaskSolution` подмешивается как «Правильная программа» (эталон; страница
  шлёт `nodeId`); нет решения — модель опирается только на промпт
  (`FindErrorModeBuilder`).
- `ai/routing.py` — WebSocket URL-маршруты (`/ai/chat/ws/<client_id>`).
- `ai/models.py` — ORM-модели домена (Prompt/SharedPrompt/Topic/Task/логи/ARM/
  PromptLab/CheckAI/таски/группы доступа/гостевой доступ/UpdateLog/AuthorAlias и др.);
  capability-метаданные моделей — не тут, см. `model_clients/registry.py`.
- `ai/serializers.py` — лёгкие сериализаторы для API-ответов (локализация через
  `ai/core/i18n.py`).
- `ai/urls.py` — страницы, `/ai/assets/`, `/ai/metrics`, `/ai/transcribe/`,
  `/ai/my-models/*`, `/ai/docs/*`; `/ai/api/*` — в `DjangoTest/urls.py`;
  админка — `ai/admin/urls.py` (подключается на `/ai/admin/`).
- `ai/signals.py` — сигналы (в т.ч. инвалидация кэша даты последнего обновления);
  `ai/apps.py` — `post_migrate` и фоновые очереди/планировщик при старте.
- `ai/templates/ai/` — клиентские страницы (`chat`, `decide-task`, `find-error`,
  `my_models`, `problem_workspace`, `set-password`; общая шапка — `_top_panel.html`,
  активный режим — контекст `active_page`).
- `ai/templates/admin/ai/` — кастомные страницы админки (ARM, Prompt Lab, Check AI,
  журнал, таски, модель-статус, тест-консоль и т. д.); `ai/templates/admin/` —
  переопределения Django admin (`base_site.html`, `change_list.html`, `filter.html`).
- `ai/templatetags/` — шаблонные теги (Check AI и др.).

### Подпакеты `ai/`

- `ai/core/` — инфраструктура: `constants.py`, `env_mode.py` (правило «есть прокси →
  прод, нет → локально»), `debug.py`, `http_utils.py` (`safe_relative_url`,
  `resolve_dl_session_id`), `i18n.py` (RU/EN/FR, `get_localized_name/text`),
  `metrics.py` (Prometheus `/ai/metrics`), `throttling.py` (per-user rate limiting:
  120 WS / 200 HTTP за 60с; `AI_HTTP_POLL_RATE_LIMIT` — повышенный для polling),
  `check_ai_results.py` (пороги/константы Check AI).
- `ai/auth/` — `middleware.py` (`ExternalAuthMiddleware`: SWR-кэш identity,
  stale-while-revalidate, tombstone на 401; `CsrfSessionFallbackMiddleware`),
  `external.py` (DLSID-проверка через `EXTERNAL_AUTH_API_URL`),
  `account.py` (создание/обновление Django User + `ExternalDLAccount`),
  `backends.py` (внешний admin backend).
- `ai/integrations/` — `dl_api_client.py` (DL REST client + flow «Тестирование»,
  `DLApiError`, `dl_error_response`, `dl_verdict_from_comment`),
  `email.py` (почтовые уведомления/рассылки).
- `ai/api/` — HTTP API «Check AI» для серверной интеграции с DL (`check_ai.py`;
  single/similar/batch endpoints в `DjangoTest/urls.py`).
- `ai/services/` — бизнес-логика (consumers и admin views оркестрируют, логика здесь):
  - чат/вызов моделей: `model_caller.py`, `message_composer.py` (ModeMessageBuilder'ы),
    `prompt_resolver.py`, `conversation_history.py` (реэкспорт), `log_writer.py`,
    `auth.py` (WS-auth + identity/format_ai_disabled_reason), `token_usage.py`;
  - модели: `model_health.py` (ежедневный health-check + прогресс), `model_stats.py`
    (статистика/quality scores), `catalog.py` (справочники), `cache_epochs.py`;
  - задачи/DL: `task_registry.py`, `task_language_status.py`, `dl_course_tree.py`,
    `dl_test_data.py`, `solution_cache.py`, `code_carver.py`, `grading.py`,
    `language_requirements.py`, `msk_time.py`;
  - «В чём ошибка?»: `find_error_catalog.py`, `find_error_collector.py`,
    `find_error_import.py`, `find_error_repair.py`, `find_error_selection.py`;
  - Check AI: `check_ai_queue.py`, `check_ai_archive.py`, `similar_check.py`,
    `pangram_client.py`;
  - пользователи/доступ: `user_models.py`, `user_directory.py`, `user_search.py`,
    `guest_access.py`, `education_directory.py`, `education_backfill.py`,
    `task_developers.py`, `github_pr_tasks.py`;
  - прочее: `onboarding.py`, `docs.py`, `doc_translation.py`, `auto_translate.py`,
    `file_upload.py`, `job_queue.py` (общая Redis-очередь), `prompt_debug.py`.
- `ai/runners/` — фоновые раннеры:
  - `arm_runner.py` — async ARM runner; in-memory live job, DB
    (`AIModelTestRun`/`Result`) source of truth; батч-солв, перезапуски пар, карвер
    кода — gotchas-deep. Подписи модели (`Код:`, `**Код**:`, `Функция main():` и т. п.)
    вычищает `services/code_carver.py::strip_prose_heading_lines` (оба режима +
    финальный гейт всех языков). Чекбокс «учитывать решённые задачи»
    (`use_solution_examples`, batch-solve) — few-shot из `TaskSolution` + память
    прогона; снят → модель получает только промпт и условие (флаг в `run_params`,
    переживает перезапуск нерешённых пар).
  - `prompt_lab_runner.py` — «Пакетный поиск ошибок» (`PromptLabRun`/`PromptLabResult`,
    один последовательный worker: detect → fix → DL; БД — source of truth, live-прогресс
    в `_LAB_JOBS`/полях run) + страница `ai/admin/prompt_lab.py`/
    `ai/templates/admin/ai/prompt_lab.html`; ZIP/DL-импорт — `services/find_error_import.py`;
    промпт/разбор фиксера — `services/find_error_repair.py`; метрики кодов —
    `services/grading.py` (`parse_error_codes`/`compare_error_codes`/
    `aggregate_error_code_metrics`, детерминированно, без LLM-judge). Долгие прогоны
    уходят в Redis-очередь (`services/job_queue.py`) и контейнер `prompt-lab-worker`
    (`manage.py run_prompt_lab_worker`); web только ставит задание и поллит прогресс из БД.
    В журнале прогон — ОДНА запись `AIRequestLog` (`mode=find_error_batch`, `lab_run_id`),
    а не запись на пару: строка `_ai_lab_row.html` + ленивая развёртка
    `_ai_lab_detail.html` (`prompt_lab/journal.js`) со сводкой по моделям и статистикой
    кодов ошибок (`report.models[].per_code`; missed = не найденные моделью коды),
    снапшот — `/ai/request_logs/<id>/lab-snapshot/`, живые счётчики —
    `/ai/request_logs/lab-counters/`.
  - `console_runner.py` — runner тест-консоли (subprocess `manage.py test ai
    --settings=DjangoTest.test_settings`; логи в `BASE_DIR/logs/test_console/`).
    Имена логов валидируются `_LOG_FILENAME_RE` (path-traversal barrier).
- `ai/model_clients/` — `registry.py` (id → handler/title/capabilities, `registry.handler()`,
  `MODEL_CATALOG_KEYS`), `_base.py` (`BotPoolClient` — весь Puppeteer-пул-протокол,
  `bearer_headers`, `proxy_bypass_session`, `make_table_handlers`),
  `web_deepseek.py`/`web_kimi.py` (тонкие конфиги пулов), `config.py` (.env tokens/proxy),
  `exceptions.py` (`humanize_model_error`, `map_http_error`), `history.py`
  (`ConversationHistory`), провайдеры `groq.py`/`openrouter.py`/`sambanova.py`/`ollama.py`.
- `ai/admin/` — custom `ai_admin_site` на `/ai/admin/`; `site.py` (permission logic,
  baseline-модель), `permissions.py`, `models.py` (+ `forms.py`, `changelist.py`,
  `search.py`), `urls.py` (все custom routes), `apps.py` (re-export). Доменные views:
  `arm.py`, `prompt_lab.py` + `prompt_lab_selection.py`, `check_ai.py`, `batch_check.py`,
  `find_error_cases.py`, `request_logs.py`, `active_runs.py`, `pinned.py`, `export.py`,
  `model_status.py`, `tasks.py`, `test_console.py`, `tokens.py`, `updates.py`,
  `access_groups.py`, `user_models.py`, `guest_mode.py`, `onboarding.py`, `docs.py`,
  `dl_api_requests.py`, `db_transfer.py`, `prompt_defaults.py`, `my_prompt.py`;
  `emails/` (рассылки) и `test_data/` (эмулятор DL). Права страниц, «Посмотреть как…»,
  доска «Таски», журнал запросов, онбординг — gotchas-deep.
- `ai/tests/` — тесты по доменам: `test_auth.py`, `test_chat.py`, `test_arm.py`,
  `test_admin.py`, `test_prompts.py`, `test_models_health.py`, `test_dl_api.py`,
  `test_find_error.py`, `test_check_ai_api.py`, `test_check_ai_batch.py`,
  `test_pangram_client.py`, `test_user_models.py`; общие хелперы/миксины — `helpers.py`.
- `ai/management/commands/` — `scheduler`, `run_arm_worker`, `run_prompt_lab_worker`,
  `run_check_ai_worker`, `check_models_health`, `sync_update_log`, `reset_model_stats`,
  `backfill_education_names`, `backfill_arm_failure_reasons`, `fix_arm_verdicts`,
  `reextract_arm_codes`, `delete_arm_run`, `import_find_error_cases`,
  `seed_find_error_prompt`, `fetch_find_error_references`, `translate_prompts`,
  `auto_translate`, `prune_request_logs`, `link_author_aliases`.
- `ai/migrations/` — миграции БД (текущая схема, включая 0041/0042 по локализации
  `*_ru`, гостевой доступ, Check AI, Prompt Lab, таски, AuthorAlias и др.).

### Root-level

- `DjangoTest/` — Django-конфиг: `settings.py`, `test_settings.py`, `urls.py`
  (wiring `/health`, `/ai/`, `/ai/admin/`, `/ai/api/*`), `asgi.py`, `wsgi.py`.
- `Dockerfile` — multi-stage: `web` (Python/Daphne), `scheduler`, workers,
  `pools` (Node + Chromium, без Python); `docker-compose.yml` — `web`, `scheduler`,
  `db`, `redis`, `redis-channels`, `nginx`, `deepseek-pool`, `kimi-pool`,
  `prompt-lab-worker`, `arm-worker`, `check-ai-worker`.
- `WebPools/` — общий код обоих пулов: `api/` (`server.js`, `botManager.js`,
  `index.js`, `config.js`, `openaiFormat.js`), `sites/` (`deepseek.js` :3000,
  `kimi.js` :3001; `site.profileRoot`, отдельный `KIMI_*` env), `worker/`
  (`bot.js`, `core/`, `modules/promtps.js`, `utils/`), `tests/`.
  Порты пулов не публикуются наружу; web ходит по `BOT_POOL_URL`/`KIMI_POOL_URL`.
- `WebDeepseek/` и `WebKimi/` — runtime-данные пулов: Chrome-профили
  `worker/.chrome-profiles/bot-{1,2,3}` и логи (в git не хранятся, см. `.gitignore`).
  `WebKimi/seed.js` — ручной засев Chrome-профиля Kimi, НЕ ТРОГАТЬ.
- `scripts/` — `deploy.sh` (режимы full/pools/restart, preflight, откат),
  `deploy_if_changed.sh`, `health_check.sh` + `lib/health.sh`
  (`curl --noproxy '*'`, общий health-контракт), `lib/notify.sh`,
  `backup_runner.sh`, `check_dl_test_data.py`, `setup_hooks.sh` + `hooks/`
  (`post-merge`, `pre-push`), `systemd/`, `tests/test_deploy_scripts.sh`.
- `docs/` — вся документация: `CHECK_AI_API.md`, `DOCX.md`,
  `Документация для разработчика.md`, `БД.md`, `getting_started.md`,
  `web_deepseek_bot.md`, `github-automation.md`, `dl-rest-api.md` +
  `dl-rest-api.json`, `find_error_prompt.md`, `tz_prompt_engineer_arm.md`,
  `llm_hardware_recommendations.md`, `prompts/`, DOCX-копии.
- `static/` — статика проекта (`admin/js`, `admin/css`, `admin/ai`, `admin/test_data`,
  `base/`); стоковые файлы Django admin не дублируются (берутся из пакета).
- `nginx/` — reverse-proxy (resolver + upstream для пересоздания web);
  `db_import/` — обмен дампами БД; `.github/workflows/` — PR-проверки, gate,
  deploy; `requirements.txt`, `package.json`, `.env.example`, `manage.py`.
