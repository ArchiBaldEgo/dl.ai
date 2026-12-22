# dl.ai

Django + Channels (ASGI, Daphne). UI and API live under `/ai/...`; доступ берётся из сессии основного сайта через middleware и cookie `DLSID`.

## Регламент работы для студентов (обязательно)

1. Студент берёт текущий проект и выполняет своё ТЗ **только в своей отдельной ветке со своей фамилией**.
2. После завершения работы студент открывает Pull Request из своей ветки в `main`.
3. Изменения проверяются через нейросеть и вручную перед подтверждением.
4. Если всё корректно, PR мерджится в `main`, затем изменения выкатываются на боевой `dl`.
5. Если есть ошибки или ТЗ выполнено неверно, отправляется обратная связь на почту.

Перед началом работы студент должен отправить письмо на `vadik2005guryanov@gmail.com` с:
- своим `GitHub nickname` (username);
- своей почтой для связи.

## Обратная связь

`vadik2005guryanov@gmail.com`

## Документация

- [Вся документация одним файлом (DOCX.md)](docs/DOCX.md)
- [Инструкция для пользователя](docs/DOCX.md#инструкция-для-пользователя)
- [Инструкция для разработчика промптов](docs/DOCX.md#инструкция-для-разработчика-промптов)
- [Инструкция для тестера](docs/DOCX.md#инструкция-для-тестера)
- [Инструкция для системного администратора](docs/DOCX.md#инструкция-для-системного-администратора)
- [Инструкция для суперадмина](docs/DOCX.md#инструкция-для-суперадмина)
- [Инструкция для разработчика](docs/DOCX.md#инструкция-для-разработчика) / [подробная техническая документация](docs/Документация%20для%20разработчика.md)
- DOCX-копии инструкций: [пользователя](docs/Документация%20для%20пользователя.docx), [тестера](docs/Документация%20для%20тестера.docx), [системного администратора](docs/Документация%20для%20сисадмина.docx), [суперюзера](docs/Документация%20для%20суперюзера.docx)
- [База данных: что, где и как устроено](docs/БД.md)
- [Разработчику препромпта «В чём ошибка»](docs/find_error_prompt.md)
- [Промпт фиксера C-МПА (массивы)](docs/prompts/find_error_cmpa_arrays.ru.txt) / [промпт фиксера C-МПА](docs/prompts/find_error_repair_cmpa.ru.txt)
- [ТЗ промпт-инженера: ARM](docs/tz_prompt_engineer_arm.md)
- [Рекомендации по железу для LLM](docs/llm_hardware_recommendations.md)
- [Путь новичка: запуск с нуля (WSL2 + Docker)](docs/getting_started.md)
- [Bot pool (Web DeepSeek)](docs/web_deepseek_bot.md)
- [Check AI: HTTP API для интеграции с DL](docs/CHECK_AI_API.md)
- [DL REST API: справочник](docs/dl-rest-api.md) / [OpenAPI-спека JSON](docs/dl-rest-api.json)
- [Десять идей оптимизации](docs/десять_идей_оптимизации.md)
- [Запуск на сервере](DEPLOY.md)
- [Авто-мерж PR и деплой](docs/github-automation.md)

## Структура проекта

```
ai/                         Django-приложение (app label `ai`)
  core/                     инфраструктура: constants, env_mode, debug, http_utils, i18n,
                            metrics, throttling, check_ai_results
  auth/                     внешняя аутентификация: middleware (ExternalAuthMiddleware,
                            CsrfSessionFallbackMiddleware), external (DLSID → dl.gsu.by),
                            account, backends
  integrations/             клиенты внешних систем: dl_api_client (DL REST API + вердикты),
                            email
  api/                      HTTP API «Check AI» для серверной интеграции с DL
  services/                 бизнес-логика: model_caller, message_composer, prompt_resolver,
                            model_health, model_stats, task_registry, task_language_status,
                            dl_course_tree, dl_test_data, solution_cache, code_carver, grading,
                            find_error_*, check_ai_*, user_models, user_directory, user_search,
                            guest_access, file_upload, job_queue, onboarding, docs, token_usage...
  runners/                  фоновые раннеры: arm_runner, prompt_lab_runner, console_runner
  model_clients/            registry, _base (BotPoolClient-протокол), config, exceptions,
                            history, web_deepseek, web_kimi, groq, openrouter, sambanova, ollama
  admin/                    кастомная админка /ai/admin/: site, urls, permissions, models,
                            arm, prompt_lab, check_ai, batch_check, request_logs, tasks,
                            model_status, test_console, updates, access_groups, user_models...
  tests/                    тесты по доменам (test_auth, test_chat, test_arm, test_admin,
                            test_check_ai_*, test_models_health...) + helpers.py
  management/commands/      scheduler, run_arm_worker, run_prompt_lab_worker,
                            run_check_ai_worker, check_models_health, sync_update_log,
                            translate_prompts, import_find_error_cases...
  migrations/               миграции БД
  templates/ai/             клиентские страницы (chat, decide-task, find-error, my_models,
                            _top_panel и др.)
  templates/admin/ai/       кастомные страницы админки (ARM, Prompt Lab, Check AI, журнал,
                            таски, модель-статус, тест-консоль...)
  templatetags/             шаблонные теги
  models.py, views.py, urls.py, consumers.py, routing.py, serializers.py, signals.py, apps.py
                            стандартные точки входа Django
DjangoTest/                 Django-конфиг: settings, test_settings, urls, asgi, wsgi
WebPools/                   общий код бот-пулов DeepSeek (:3000) и Kimi (:3001):
                            api/ (server, botManager), sites/ (deepseek.js, kimi.js),
                            worker/ (bot.js, core, modules, utils), tests/
WebDeepseek/, WebKimi/      runtime-профили Chrome bot-{1,2,3} и логи пулов (в git не хранятся)
WebKimi/seed.js             ручной засев Chrome-профиля Kimi
static/                     статика проекта (стоковые файлы Django admin не дублируются)
scripts/                    deploy.sh, deploy_if_changed.sh, health_check.sh, lib/health.sh,
                            backup_runner.sh, notify.sh, check_dl_test_data.py, hooks/, systemd/
docs/                       документация (DOCX.md, БД.md, CHECK_AI_API.md,
                            Документация для разработчика.md, dl-rest-api.md/json, prompts/...)
db_import/                  папка обмена дампами БД
nginx/                      конфиг reverse-proxy
.github/workflows/          PR-проверки, gate, деплой
Dockerfile                  multi-stage: web, scheduler, workers, pools (Node + Chromium)
docker-compose.yml          web, scheduler, db, redis, redis-channels, nginx,
                            deepseek-pool, kimi-pool, prompt-lab-worker, arm-worker,
                            check-ai-worker
```

## Разграничение доступа к промптам (Prompt ACL)

- Рабочие группы доступа — встроенные `AIAccessGroup` («Пользователи», «Разработчик промптов», «Разработчик»); Django-группа `prompt_developer` больше не используется.
- Новый пользователь попадает только в «Пользователи» (прав нет, входа в админку нет). Роли выдаёт суперюзер на «Группах доступа» (`/ai/admin/ai-groups/`).
- Участник «Разработчика промптов» видит ARM и все промпты в `/ai/admin/ai/prompt/`.
- Ссылка "Мой промпт" открывает только свои/закреплённые промпты (`/ai/admin/ai/prompt/?mine=1`).
- Создаваемый разработчиком промпт автоматически закрепляется за ним (`owner`) и добавляет его в `editors`.
- Редактировать разработчик может только свои промпты (`owner`) и ранее назначенные через `editors`; чужие — только просмотр.
- Блок «Доступ» своего промпта доступен владельцу/редактору: соредакторов он добавляет сам (поиск по ФИО/логину/DL-id). Смену `owner` и правку чужих промптов делает администратор/сотрудник.

## Доска «Таски»: поручение и авто-роль «Разработчик»

- Суперюзер поручает таск **любому активному пользователю** (`/ai/admin/tasks/users/search/`): поиск по ФИО в любом порядке, инициалам, точному id и форме `id_12345` (единые правила — `ai/services/user_search.py`).
- Если человек не в группе «Разработчик», он зачисляется туда автоматически, чтобы увидел доску; факт авто-выдачи запоминает `AIDevTaskDeveloperGrant`.
- После закрытия **последнего** активного таска авто-роль снимается. Членство, добавленное вручную через «Группы доступа», маркера не имеет и никогда не снимается автоматикой; ручной toggle на «Группах доступа» маркер очищает. Владелец правила — `ai/services/task_developers.py`.

Команды для сервера (через Docker):

```bash
docker compose --env-file .env exec -T web python manage.py shell -c "from ai.models import Prompt; print(*[f'{p.id}: {p.prompt_name} | owner={(p.owner.username if p.owner else \"-\")} | editors={[u.username for u in p.editors.all()]}' for p in Prompt.objects.select_related('owner').prefetch_related('editors').order_by('id')], sep='\n')"
```

```bash
docker compose --env-file .env exec -T web python manage.py shell -c "from django.contrib.auth.models import User; print(*[f'{u.id}: {u.username}' for u in User.objects.order_by('username')], sep='\n')"
```

## Локальный запуск (Docker, один комплект)

> Полный путь «с нуля» для человека без опыта — в [docs/getting_started.md](docs/getting_started.md) (WSL2, вплоть до кнопок). Ниже — краткий рецепт.

Один комплект Docker обслуживает и локальный запуск, и прод: отдельных
override-файлов и локальных флагов не нужно. Режим определяется автоматически
по единому правилу (`ai/core/env_mode.py`): **есть прокси в `.env` → prod; прокси
пуст/отсутствует → локальный запуск**.

1. Установите Docker и войдите в группу:

```bash
sudo apt update && sudo apt install -y docker.io docker-compose
sudo systemctl enable --now docker
sudo usermod -aG docker "$USER" && newgrp docker
```

2. Создайте минимальный `.env` (секрет Django + учётка локальной БД — всё прочее приложение подставит само):

```bash
printf 'SECRET_KEY=django-insecure-%s\nDB_USER=localai\nDB_PASSWORD=local-ai-db-pass-01\n' "$(python3 -c 'import secrets; print(secrets.token_urlsafe(40))')" > .env
```

   Ключи моделей (`OLLAMA_API_KEY`/`OPENROUTER_API_KEY`) допишите в `.env` через редактор (запросите у владельца проекта). Строки `HTTP_PROXY=`/`HTTPS_PROXY=` НЕ заполняйте — именно пустые прокси означают «локально». Остальные переменные, если понадобятся, — с подписями в `.env.example`.

3. Запуск одной командой (первая сборка 10–20 минут, последующие быстрее):

```bash
docker compose up -d --build
```

4. Откройте `http://localhost:8000/ai/chat/` — вы автоматически залогинены под
`dev_admin` (суперпользователь); `/ai/admin/` доступен полностью. Через nginx
тот же сайт: `http://localhost:8080/ai/chat/`.

Остановить / посмотреть логи:

```bash
docker compose down
docker compose logs -f web
```

Ожидаемые локально деградации (это не баги): фичи, требующие живой сессии
dl.gsu.by («Реши задачу» через DL, «Тестирование», ARM batch-solve), сообщат
«sessionId обязателен» / «Нет DLSID»; модели `Web_DeepSeek`/`Web_Kimi` офлайн
(пулы требуют seed-логина, см. [docs/web_deepseek_bot.md](docs/web_deepseek_bot.md)).

**Prod** — тот же `docker compose up -d --build` на сервере, где в `.env`
прописан корпоративный прокси: миграции делаются по [DEPLOY.md](DEPLOY.md).

## Run (production)

See [DEPLOY.md](DEPLOY.md).

## Git hooks (установка после clone)

После `git clone` выполните один раз:

```bash
bash scripts/setup_hooks.sh
```

Это установит:
- **post-merge** — после `git pull` автоматически добавляет новые коммиты в таблицу `UpdateLog` (раздел «Обновления» в админке).
- **pre-push** — перед `git push` синхронизирует `UpdateLog` с локальными коммитами.

Hooks работают только на хосте (где есть `git`), подключаясь к Docker-контейнеру `web` для записи в БД.

## Журнал обновлений (UpdateLog)

В админке есть раздел **«Обновления»** (`/ai/admin/updates/`) — доступен только супер-админам.
Содержит таблицу всех коммитов: дата, содержание (на русском), автор.
Доступны фильтрация по автору, диапазону дат и текстовый поиск.

Таблица `UpdateLog` синхронизируется с `git log` командой `sync_update_log`.
Начиная с этой версии она **запускается автоматически при старте контейнера**
(см. `CMD` в `Dockerfile`), поэтому новые коммиты подтягиваются сразу после
`docker compose up -d --build`. Явный вызов
(`docker compose exec -T web python manage.py sync_update_log`) нужен только чтобы
подтянуть коммиты без перезапуска контейнера; git-хуки (`post-merge`/`pre-push`)
синхронизируют её и при `git pull`/`git push`.

Дата последнего обновления отображается на главной странице чата
(правый нижний угол, формат `dd.mm.yyyy`) и синхронизируется с последней записью в `UpdateLog`.

## Daily model availability checks

- Model health checks are executed once per day for the 04:00 MSK window.
- The scheduler starts automatically in web server processes (Daphne/Gunicorn/Uvicorn or Django runserver child process).
- To disable the built-in scheduler, set `AI_DISABLE_HEALTH_SCHEDULER=1`.

Manual run:

```bash
python manage.py check_models_health
python manage.py check_models_health --force
```

## Проверка выдачи тестовых данных DL (без Docker)

Входные/эталонные данные проваленного теста выдаёт сам dl.gsu.by — наше приложение
их не вычисляет. Поэтому «в карточке пары нет блока „Входные данные / Выходные
данные (эталон)“» почти всегда означает, что DL отказал (`canGetData: false` или
HTTP 403), а не что мы неправильно спросили. Проверить это можно обычной командой
без контейнера и без зависимостей — только стандартная библиотека Python:

```bash
python3 scripts/check_dl_test_data.py --session '{DLSID}' --queue 15246074
```

- `--session` — кука `DLSID` с dl.gsu.by (F12 → Application → Cookies); сессия
  должна совпадать с той, из-под которой решение отправлялось в DL — данные
  отдаются по правам владельца решения.
- `--queue` — `queueId` решения DL (виден в карточке пары / в журнале запросов).
- `--test N` — проверить конкретный номер теста, не спрашивая `get-failed-tests`.
- `--base URL` / `--insecure` — другой хост и без проверки TLS (локальная отладка);
  без `--base` адрес берётся из `EXTERNAL_AUTH_API_URL` (как в приложении).
- `--json` — напечатать тела ответов целиком.

Скрипт обращается к тем же двум эндпоинтам DL API, что и приложение
(`ai/services/dl_test_data.py`): `POST /restapi/get-failed-tests`
(`isFinished`, `tests[].canGetData`, `tests[].message`) и
`POST /restapi/get-test-data` (`input`, `expectedOutput`). Код выхода: `0` —
данные получены, `1` — DL не отдал ничего (или запрос не удался).

Типичный отказ обычной учётки:

```
get-failed-tests → HTTP 200 · isFinished=True · тестов: 1
  тест 1 · canGetData=False · [test1]: Тест не прошел: y sgn[2]: -20.
Итог: DL не разрешил выдачу данных (canGetData=false).
```

Это ограничение курса на dl.gsu.by (права на выдачу тестовых данных, «только
первый тест» и т. п.), наша сторона его не обходит.
