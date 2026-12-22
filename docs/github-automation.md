# Авто-мерж PR и деплой

Цепочка: PR в `main` → проверки → сверка с таском → approve ботом → squash-merge →
деплой на сервер с health-check и откатом.

## Как это работает

1. **PR checks** (`.github/workflows/pr-checks.yml`) — на каждый PR в `main`.
   На GitHub-hosted runner выполняет:
   - `python manage.py check`;
   - `makemigrations --check --dry-run`;
   - `python manage.py test ai --settings=DjangoTest.test_settings`.
   Секретов у этого workflow нет: код PR считается недоверенным.
2. **PR gate** (`.github/workflows/pr-gate.yml`) — запускается после завершения
   «PR checks» (`workflow_run`). Выполняется из `main`, поэтому код PR не может
   подменить саму проверку. Спрашивает приложение:
   `POST /ai/api/github/pr-verdict/` с Bearer-токеном `AI_GITHUB_PR_TOKEN`.
   Приложение отвечает, совпадает ли `автор + точное название PR` с активным
   таском, взятым этим человеком (связь — `AuthorAlias.user`).
   В конце gate отправляет почтовое уведомление о результате (успех/ошибка,
   причина, ссылка на лог, а при падении — хвост лога тестов) на адреса из
   `GITHUB_PR_NOTIFY_EMAILS` через `POST /ai/api/github/notify/` (тот же
   Bearer-токен; письмо уходит с корпоративного ящика бота через
   `ai/integrations/email.py`). Сбой отправки письма не влияет на мерж.
3. Если всё совпало — бот ставит Approve и мержит **ровно проверенный SHA**
   (`merge_method=squash`). Тело PR записывается в сообщение squash-коммита;
   после `git pull` команда `sync_update_log` сохраняет его в
   `UpdateLog.details`, и на странице «Обновления» при клике по записи
   появляется блок **«Описание PR»**. Иначе бот обновляет один комментарий
   в PR с причиной.
4. **Деплой на сервер**. В закрытой сети (наш случай) GitHub-hosted runner
   не может достучаться до приватного `10.x`, поэтому деплой делает
   **systemd-таймер на сервере** (`scripts/systemd/dlai-deploy.timer`):
   раз в минуту проверяет `origin/main` и запускает `scripts/deploy.sh`
   (ff-only pull, migrate, collectstatic, `/health`, откат). Если у сервера
   есть публичный SSH/jump host, можно вместо таймера запускать workflow
   `Deploy` вручную.

## Настройка (один раз)

### 1. Бот-аккаунт

1. Создайте отдельный GitHub-аккаунт (например, `dlai-bot`).
2. Добавьте его в `ArchiBaldEgo/dl.ai`: **Settings → Collaborators → Add people**,
   роль **Write**. Без write-доступа approve/merge не сработают.
3. Под ботом выпустите токен:
   - **fine-grained PAT**: Repository access — только `ArchiBaldEgo/dl.ai`;
     Permissions — **Contents: Read and write**, **Pull requests: Read and write**;
   - **или classic PAT**: достаточно `repo` (или только `public_repo`, если
     не нужен доступ к приватным репозиториям). `workflow` не нужен: PR с
     `.github/**` авто-мержем не мержатся.
4. В репозитории: **Settings → Secrets and variables → Actions → New repository
   secret** → имя `BOT_TOKEN`, значение — токен бота.

> `GITHUB_TOKEN` из Actions здесь не подходит: он не может одобрять PR, а merge
> им не запускает downstream-workflow деплоя.

### 2. Общий секрет приложения

1. Сгенерируйте токен:
   `python -c "import secrets; print(secrets.token_urlsafe(32))"`.
2. Пропишите его в `.env` на сервере: `AI_GITHUB_PR_TOKEN=...`.
3. Добавьте тот же токен секретом репозитория `AI_GITHUB_PR_TOKEN`.
4. Добавьте переменную репозитория (**Variables**, не secret):
   `AI_APP_BASE_URL=https://dl.gsu.by` (без слэша в конце).

Если `AI_GITHUB_PR_TOKEN` пуст, эндпоинт отвечает `503` — авто-мерж выключен.

Почтовые уведомления о PR (опционально): добавьте в `.env` на сервере
`GITHUB_PR_NOTIFY_EMAILS=dolinsky@gsu.by` (несколько адресов — через запятую)
и убедитесь, что заданы `DL_EMAIL_BOT_USERNAME` / `DL_EMAIL_BOT_PASSWORD`
(тот же ящик бота, что и письма из админки). Пустое значение = письма
отключены (эндпоинт отвечает `200 skipped`). Адресаты берутся только из
`.env` — из workflow или заголовка PR их подменить нельзя.

Для описаний PR в «Обновлениях» новый squash-коммит уже несёт тело PR.
Старые записи можно дозаполнить из GitHub API (нужен доступ к
`api.github.com`; при частых запросах добавьте read-only `GITHUB_API_TOKEN`
в `.env` — classic-токен можно выпустить **без scopes**, для публичного
репозитория этого достаточно и лимит будет 5000 запросов/час):

```bash
docker compose --env-file .env exec -T web python manage.py sync_update_log --backfill-details
```

### 3. Деплой на сервер

**Вариант A (наш случай): systemd-таймер на сервере.** Никакого входящего
SSH не нужно — сервер сам проверяет GitHub. Установка (от `archi`):

```bash
mkdir -p ~/.config/systemd/user
cp scripts/systemd/dlai-deploy.service scripts/systemd/dlai-deploy.timer ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now dlai-deploy.timer
systemctl --user list-timers dlai-deploy.timer
```

Проверка вручную (ничего не задеплоит, если `main` не изменился):

```bash
systemctl --user start dlai-deploy.service
tail -n 5 backups/deploy.log
```

Таймеру нужен lingering (`loginctl enable-linger archi`), иначе он работает
только пока пользователь залогинен; на этом сервере lingering уже включён
для бэкапа.

**Вариант B: SSH из GitHub Actions** — только если у сервера есть публичный
SSH, проброс порта или jump host. На любой машине:

```bash
ssh-keygen -t ed25519 -f dlai_deploy -N '' -C github-actions-deploy
```

Публичную часть добавьте на сервер в `~archi/.ssh/authorized_keys` **с
ограничениями** (одна строка, обязательно в начале):

```text
command="/home/archi/dlai/scripts/deploy.sh",no-port-forwarding,no-agent-forwarding,no-X11-forwarding,no-pty ssh-ed25519 AAAA... github-actions-deploy
```

Секреты репозитория:

| Имя | Значение |
| --- | --- |
| `DEPLOY_SSH_KEY` | содержимое `dlai_deploy` (приватный ключ) |
| `DEPLOY_HOST` | хост/IP сервера, доступный из интернета |
| `DEPLOY_USER` | `archi` |
| `DEPLOY_PORT` | SSH-порт (если не 22; можно не задавать) |
| `DEPLOY_KNOWN_HOSTS` | вывод `ssh-keyscan -H <host>` |

Проверка вручную:

```bash
ssh -i dlai_deploy archi@<host> deploy
```

Должен выполниться только `scripts/deploy.sh`, любые другие аргументы
игнорируются.

### 4. Защита `main`

**Settings → Branches → Add branch protection rule** (или Rulesets):

- Require a pull request before merging;
- Require status checks to pass → выберите check, который в списке выглядит
  как **`PR checks / tests`** (job `tests`);
- запретить force-push и удаление ветки;
- **не** включайте «Include administrators» — владелец `ArchiBaldEgo` останется
  bypass-актором;
- не включайте «Require review from Code Owners» (в `CODEOWNERS` указан владелец).

### 5. Привязка «Авторы коммитов» → пользователи

Авто-мерж использует `AuthorAlias.user`. Заполните её:

```bash
docker compose --env-file .env exec -T web python manage.py link_author_aliases --dry-run
docker compose --env-file .env exec -T web python manage.py link_author_aliases
```

Команда связывает только однозначные совпадения по ФИО. Неоднозначные и
ненайденные записи она печатает — привяжите их вручную:
`/ai/admin/ai/authoralias/` (поле «Пользователь dl.ai»).

## Первый запуск

1. Настройте секреты и деплой (пункты 1–4 выше).
2. Выкатите код автоматизации на сервер **вручную**:
   `git pull && docker compose --env-file .env up -d --build && docker compose exec -T web python manage.py migrate`.
   Если push в `main` уже запустил workflow `Deploy`, а `scripts/deploy.sh` на
   сервере ещё нет — первый прогон упадёт; это ожидаемо, ручной выкатки
   достаточно.
3. Выполните `link_author_aliases --dry-run`, затем без флага; оставшиеся ники
   привяжите в админке.
4. Включите защиту `main`.
5. Проверьте сквозной сценарий на тестовой ветке.

## Правила и ограничения

- **Точное совпадение**: заголовок PR должен полностью совпадать с названием
  активного таска. Опечатка = нет авто-мержа (бот напишет причину).
- **Только свой таск**: таск должен быть взят тем же человеком, чей GitHub-ник
  указан в справочнике; закрытые таски не считаются.
- **Deny-list**: PR, меняющий `.github/**`, `scripts/**`, `Dockerfile*`,
  `docker-compose*.yml`, `nginx/**`, `.env*`, `requirements.txt`,
  `package*.json` или `ai/services/github_pr_tasks.py`, не мержится
  автоматически — нужен ручной мерж владельцем. Это защищает деплой, CI и
  саму логику сверки от подмены вместе с обычным кодом.
- **Гонка**: если после проверки в PR прилетел новый коммит, мерж не
  выполняется — ждём новую проверку.
- **Откат** в `deploy.sh` возвращает код, но не откатывает миграции БД.
  Рискованные миграции выкатывайте вручную.

## Если что-то не работает

| Симптом | Что проверить |
| --- | --- |
| `503` от `/ai/api/github/pr-verdict/` | `AI_GITHUB_PR_TOKEN` в `.env` на сервере |
| Письма о PR не приходят | `GITHUB_PR_NOTIFY_EMAILS` и `DL_EMAIL_BOT_USERNAME`/`DL_EMAIL_BOT_PASSWORD` в `.env`; шаг «Email PR result» в логе PR gate |
| Письмо без хвоста лога | у `BOT_TOKEN` нет доступа скачать артефакт `pr-checks-logs`; ссылка на лог в письме всё равно есть |
| `401` | совпадает ли токен в `.env` и в секретах GitHub |
| «ник не найден в справочнике» | добавьте GitHub-ник в «Авторы коммитов» |
| «не привязана к пользователю» | заполните `user` у записи справочника |
| «Нет активного таска» | точное название PR, таск взят этим человеком и не закрыт |
| Deploy остановился «несохранённые изменения» | на сервере есть локальные правки; закоммитьте/уберите их и повторите |
| Deploy не проходит health | смотрите `backups/deploy.log`; скрипт уже попытался откатиться |
| PR меняет `.github/**` | это ожидаемо: авто-мерж отключён, мержить вручную |
| В «Обновлениях» пусто в «Описании PR» | у старой записи запустите `sync_update_log --backfill-details`; проверьте доступ к `api.github.com` и лимит (задайте `GITHUB_API_TOKEN`) |

Логи деплоя: `/home/archi/dlai/backups/deploy.log`.
