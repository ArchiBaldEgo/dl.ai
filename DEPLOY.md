# Запуск проекта на сервере (prod, без sudo)

Контекст для вашего кейса: логин происходит на основном сайте `https://dl.gsu.by`, и после успешной авторизации пользователь заходит в `/ai/...`. Этот репозиторий **не реализует общий логин сам по себе** (в `ai/views.py` нет `login_required`), поэтому типовой вариант для продакшена — держать этот стек **за** существующим фронтовым nginx/прокси на `dl.gsu.by`:

- основной сайт терминирует HTTPS и делает авторизацию
- запросы на `/ai/` (и WebSocket `/ai/chat/ws/...`) проксируются во внутренний порт этого стека
- сам стек слушает **порт >1024** (работает без `sudo` и не конфликтует с 80/443)

## 1. Скачать проект

```bash
git clone <URL_ВАШЕГО_РЕПО>
cd dl.ai
```

Если проект уже скачан:

```bash
git pull
```

### Установка git hooks (обязательно после clone)

```bash
bash scripts/setup_hooks.sh
```

Устанавливает:
- **post-merge** — после `git pull` показывает список новых коммитов в терминале и спрашивает, какие добавить в БД (раздел «Обновления» в админке): `a` = все, номера/диапазоны (`1,3-5`), Enter = ничего. Невыбранные коммиты сохраняются скрытыми — опубликовать их позже можно через `/ai/admin/ai/updatelog/` (ссылка «Скрытые записи» на странице «Обновлений»). Без терминала (TTY) импорт просто откладывается до следующего интерактивного запуска.
- **pre-push** — то же самое по вашим локальным коммитам перед `git push`.

## 2. Создать `.env`

**Минимум, без которого локально не запустится.** В `.env` должны быть
обязательно две вещи: `SECRET_KEY` Django и учётка БД (`DB_USER`/`DB_PASSWORD`) —
у всего остального в проекте есть дефолты:

```bash
cat > .env <<'EOF'
# Секрет Django — свой: python -c "import secrets; print('django-insecure-' + secrets.token_urlsafe(40))"
SECRET_KEY=
DB_USER=dlaibd
DB_PASSWORD=свой-пароль-БД
EOF
# Вставьте SECRET_KEY, затем:
docker compose up -d --build
# → http://localhost:8000/ai/
```

Прокси в `.env` не заданы → по правилу `ai/env_mode.py` «пустой прокси →
локально» контейнер сам стартует с `DEBUG=1`, авто-логином dev_admin (без
DLSID), migrate+collectstatic на старте и выключенным скедулером свитков.

Дефолты, на которые можно опираться (все — в коде/компоузе, в `.env` НЕ нужны):

- `DB_NAME=dl_ai`, `DB_HOST=db`, `DB_PORT=5432` (сервис `db` создаётся
  с `POSTGRES_*` из `DB_USER`/`DB_PASSWORD`/`DB_NAME`);
- `EXTERNAL_AUTH_API_URL` → `https://dl.gsu.by/restapi/get-user-info`,
  кука `DLSID` (`ai/external_auth.py`);
- `DEBUG` выводится из наличия прокси; куки-домен — только на проде;
- `REDIS_URL` пустой → Django fallback на LocMemCache (однопроцессный dev);
- `OLLAMA_HOST` → без переменной дефолт `http://localhost:11434` (локальный
  сервер Ollama). Локальные ОБУЧНЫЕ модели (`…:cloud`) нужно указать явно:
  `OLLAMA_HOST=https://ollama.com` + `OLLAMA_API_KEY` (ключ ollama.com, bearer;
  REST — `https://ollama.com/api/*`). Groq/SambaNova выключены, пока не заданы
  `AI_ENABLE_GROQ`/`AI_ENABLE_SAMBANOVA`.

Всё остальное (токены моделей, прокси, бот-пулы, mail-bridge, rate-limits,
prod-значения) — смотрите и берите из `.env.example`: каждая переменная
там подписана. Для PRODUCTION копируйте `.env.example` и заполняйте вручную:

```bash
cp .env.example .env
nano .env
```

### Redis

После рефакторинга WebSocket consumer'а и внедрения rate limiting проект использует Redis через Django cache для:

- общей истории диалогов между несколькими Daphne/Gunicorn воркерами,
- корректной работы rate limiting между воркерами.

**Без Redis в multi-worker конфигурации:**

- история диалогов будет теряться при перезапуске процесса,
- разные воркеры увидят разную историю,
- rate limiting не будет работать (счётчики разные в каждом процессе).

**Значение `REDIS_URL`:**

- Внутри Docker Compose (по умолчанию): `redis://redis:6379/1`
- При локальном запуске без Docker: `redis://127.0.0.1:6379/1`

Если `REDIS_URL` не задан, Django использует `LocMemCache`. Это допустимо только для разработки с одним процессом. **Для production `REDIS_URL` обязателен.**

Рекомендуемые для продакшена переменные:

- `DEBUG=0`
- `ALLOWED_HOSTS=dl.gsu.by,dlai.gsu.by`
- `CSRF_TRUSTED_ORIGINS=https://dl.gsu.by,https://dlai.gsu.by`
- `CSRF_COOKIE_NAME=ai_csrftoken`
- `SESSION_COOKIE_NAME=ai_sessionid`
- `CSRF_COOKIE_PATH=/ai/`
- `SESSION_COOKIE_PATH=/ai/`
- `CSRF_USE_SESSIONS=1`
- (опционально) Фоллбек, если остались старые `csrftoken` cookies: их значения будут мигрироваться в сессию автоматически.
- Если используете и `dl.gsu.by`, и `dlai.gsu.by`, дополнительно задайте:
  - `CSRF_COOKIE_DOMAIN=.gsu.by`
  - `SESSION_COOKIE_DOMAIN=.gsu.by`
- `USE_X_FORWARDED_PROTO=1` (если TLS терминируется на nginx/прокси)
- `AI_USER_MODEL_SECRET_KEY` — Fernet-ключ (44 символа) для шифрования ключей
  личных AI-моделей на странице «Мои AI-модели». Без него сохранение модели
  с ключом отвечает «Сервер не настроен на хранение ключей». Сгенерировать
  один раз:
  `docker compose exec web python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
  и вписать результат в `.env`; **менять ключ нельзя** — ранее сохранённые
  ключи моделей перестанут расшифровываться.

Если прокси вам не нужен (или имя прокси не резолвится на сервере), оставьте `HTTP_PROXY/HTTPS_PROXY/PROXY` пустыми или удалите эти строки.

> **Обязательно:** убедитесь, что в `.env` есть строка `REDIS_URL=redis://redis:6379/1`. Без неё в production rate limiting и общая история диалогов работать не будут.

Если AI-токены у вас есть, тоже заполните их.

Переменные bot pool (Web DeepSeek) теперь живут в корневом `.env` — раздел `Bot pool (Web DeepSeek) worker` в `.env.example` (раньше был отдельный `WebDeepseek/.env`, теперь он не читается).

Для SambaNova можно использовать либо `SC_TOKEN`, либо `SAMBANOVA_API_KEY` (достаточно одной переменной).

Если в логине/пароле прокси есть спецсимволы (`\\`, `@`, `:`, `%`, пробел), указывайте их в URL-encoded виде.
Пример для `\\` в логине: `%5C`.
Пример:

```env
HTTP_PROXY='http://domain%5Cuser:pa%40ss@proxy.host:3128/'
HTTPS_PROXY='http://domain%5Cuser:pa%40ss@proxy.host:3128/'
PROXY='http://domain%5Cuser:pa%40ss@proxy.host:3128/'
```

Если видите `Ошибка API (код 401)`, это обычно означает одну из причин:
- пустой/неверный токен (`SC_TOKEN`/`SAMBANOVA_API_KEY`)
- токен без доступа к выбранной модели
- прокси требует авторизацию и отдает 401/подменяет ответ

## 3. Условия на сервере

Нужно заранее (один раз):

- Установленный Docker Engine
- Доступ пользователя к Docker daemon (обычно группа `docker`)
- Docker Compose v2 (`docker compose`)

Проверка:

```bash
docker version
docker compose version
docker compose ps
```

## 4. Запустить проект

Для стандартного запуска (dev-like, nginx на 8080):

```bash
docker compose --env-file .env up -d --build
docker compose --env-file .env exec -T web python manage.py migrate
docker compose --env-file .env exec -T web python manage.py collectstatic --noinput
docker compose exec -T redis redis-cli ping
docker compose ps
```

Для продакшена (nginx на 127.0.0.1:8081):

```bash
AI_NGINX_BIND=127.0.0.1 AI_NGINX_PORT=8081 docker compose --env-file .env up -d --build
docker compose --env-file .env exec -T web python manage.py migrate
docker compose --env-file .env exec -T web python manage.py collectstatic --noinput
docker compose exec -T redis redis-cli ping
docker compose ps
```

Эквивалентно вручную:

```bash
docker compose --env-file .env up -d --build
docker compose --env-file .env exec -T web python manage.py migrate
docker compose --env-file .env exec -T web python manage.py collectstatic --noinput
docker compose exec -T redis redis-cli ping
docker compose ps
```

Если нужно иначе, перед запуском задайте:

```bash
export AI_NGINX_BIND=127.0.0.1
export AI_NGINX_PORT=8081
```

Команды выше:

- соберут контейнеры
- запустят их
- выполнят миграции
- выполнят `collectstatic`

## 5. Проверить, что всё работает

Локально на сервере (внутри него):

```bash
# Проверить, что Redis отвечает (должен вернуть PONG)
docker compose exec -T redis redis-cli ping

# Проверить, что веб-часть отвечает
curl -I http://127.0.0.1:8081/ai/chat/
```

```bash
docker compose ps
docker compose logs -f web
```

## 6. Обновление из git

Просто снова выполните:

```bash
git pull
docker compose --env-file .env up -d --build
docker compose --env-file .env exec -T web python manage.py migrate
docker compose --env-file .env exec -T web python manage.py collectstatic --noinput
docker compose --env-file .env exec -T web python manage.py sync_update_log
```

Последняя строка (`sync_update_log`) заносит новые коммиты в таблицу `UpdateLog`
(раздел «Обновления» в админке `/ai/admin/updates/`). Начиная с этой версии
`sync_update_log` **также запускается автоматически при старте контейнера**
(см. `CMD` в `Dockerfile`), поэтому таблица обновляется сразу после пересборки —
явный вызов нужен только если вы хотите подтянуть коммиты без перезапуска.

Дополнительно таблица `UpdateLog` синхронизируется git-хуками:
- **post-merge** — после `git pull` автоматически добавляет новые коммиты в `UpdateLog`.
- **pre-push** — перед `git push` синхронизирует `UpdateLog` с локальными коммитами.

Если хуки не установлены, выполните один раз: `bash scripts/setup_hooks.sh`.

Если вы используете прод-порт 8081:

```bash
git pull
AI_NGINX_BIND=127.0.0.1 AI_NGINX_PORT=8081 docker compose --env-file .env up -d --build
docker compose --env-file .env exec -T web python manage.py migrate
docker compose --env-file .env exec -T web python manage.py collectstatic --noinput
docker compose --env-file .env exec -T web python manage.py sync_update_log
```

### Авто-деплой: health-проверки и откат

Авто-деплой (`scripts/deploy_if_changed.sh` по systemd-таймеру раз в минуту,
либо `scripts/deploy.sh` вручную/по SSH) проверяет здоровье сервиса в два шага:

1. **Preflight** — до `git merge` проверяется, что *текущая* рабочая версия
   проходит health. Если baseline нездоров (или сломан сам чекер), деплой не
   начинается: сломанная проверка иначе устроит шторм откатов и пересоздания
   контейнеров. Аварийный деплой при нездоровом baseline:
   `DLAI_DEPLOY_SKIP_PRECHECK=1 /bin/bash scripts/deploy.sh`.
2. **После сборки** — основной критерий «контейнер `web` healthy» (по
   `docker inspect`, т.е. healthcheck внутри контейнера), дополнительный —
   хостовый `curl --noproxy '*' http://127.0.0.1:8000/health`. Если контейнер
   healthy, а хостовый curl нет, это считается проблемой чекера/прокси, а НЕ
   деплоя: откат не выполняется, отправляется алерт.

Прокси важен: `/etc/environment` задаёт `HTTP_PROXY` без `no_proxy`, поэтому
любой `curl` к localhost без `--noproxy` уходит в корпоративный прокси и
получает `400`. Health-запросы вынесены в `scripts/lib/health.sh` (там
`--noproxy '*'`); для systemd-юнитов `no_proxy`/`NO_PROXY` продублированы в
`scripts/systemd/*.service`. Дополнительно (defense in depth) можно прописать
в `/etc/environment` (нужен root):

```bash
sudo sh -c 'printf "%s\n" \
  "no_proxy=\"localhost,127.0.0.1,db,nginx,.local\"" \
  "NO_PROXY=\"localhost,127.0.0.1,db,nginx,.local\"" >> /etc/environment'
```

Коды выхода `deploy.sh` (см. заголовок скрипта): `0` успех, `2` preflight,
`10/11/12` build/migrate/collectstatic, `20` контейнер unhealthy (откат),
`21` контейнер healthy, но хостовый чекер сломан (без отката), `30` откат
выполнен, `31` откат не поднял сервис. После неудачного деплоя того же
remote-коммита `deploy_if_changed.sh` не повторяет попытки 30 минут
(circuit breaker, `/tmp/dlai-deploy-failed-<rev>`).

**Откат возвращает код, но не миграции БД.** После отката `deploy.sh`
сверяет `django_migrations` с графом старого кода и пишет в лог/Telegram
список миграций, которых в нём нет. Новые миграции стоит делать
совместимыми с предыдущим релизом (expand/contract); в CI это страхует
`makemigrations --check`. Если откат БД всё же нужен, делайте это вручную
и только после бэкапа (`scripts/backup_runner.sh --now`), например
`docker compose exec -T web python manage.py migrate ai <target>`; обратные
миграции могут удалять данные.

Регрессионный тест health-чекера:

```bash
bash scripts/tests/test_deploy_scripts.sh
```

---

## 7. Прокси на стороне `dl.gsu.by` (важно для логина)

На внешнем nginx (основной сайт) должны быть отдельные локации для:

- статики `/ai/static/`
- websocket `/ai/chat/ws/`
- остальных запросов `/ai/`

Важно: порядок локаций должен быть именно такой (сначала static, потом ws, потом общий `/ai/`).

Готовый сниппет лежит в `nginx/external-dl.gsu.by.example.nginx-snippet`.
Это файл-шаблон для внешнего nginx: не кладите его в `/etc/nginx/conf.d` контейнера этого проекта.

Пример рабочего фрагмента:

```nginx
location ^~ /ai/static/ {
	proxy_pass http://127.0.0.1:8081/ai/static/;
	proxy_http_version 1.1;

	proxy_set_header Host 127.0.0.1;
	proxy_set_header X-Forwarded-Proto https;
	proxy_set_header X-Real-IP $remote_addr;
	proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;

	# Защита от проблем с промежуточным gzip/прокси-кэшем
	proxy_set_header Accept-Encoding "";
	proxy_redirect off;
}

location /ai/chat/ws/ {
	proxy_pass http://127.0.0.1:8081/ai/chat/ws/;
	proxy_http_version 1.1;

	proxy_set_header Upgrade $http_upgrade;
	proxy_set_header Connection "upgrade";

	proxy_set_header Host $host;
	proxy_set_header X-Forwarded-Proto https;
	proxy_set_header X-Real-IP $remote_addr;
	proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}

location /ai/ {
	proxy_pass http://127.0.0.1:8081/ai/;
	proxy_http_version 1.1;

	proxy_set_header Host $host;
	proxy_set_header X-Forwarded-Proto https;
	proxy_set_header X-Real-IP $remote_addr;
	proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
}
```

После изменения внешнего nginx:

```bash
nginx -t
sudo systemctl reload nginx
```

Проверка:

```bash
curl -I https://dl.gsu.by/ai/static/admin/css/ai.css
curl -I https://dl.gsu.by/ai/static/admin/js/chat_template.js
```

Ожидается `HTTP 200` и корректные MIME-типы (`text/css`, `application/javascript`/`text/javascript`).

## 8. Еженедельный бэкап БД в Telegram

Бэкапом управляет фоновый демон `backup_runner.sh` (systemd-юнит
`scripts/systemd/dlai-backup.service`, лежит в репо): каждый понедельник в
04:00 UTC он делает `pg_dump` через `docker exec`, кладёт архив в
`backups/` рядом с проектом, держит в ротации 3 свежих файла и отправляет
архив в Telegram.

### Куда записать токен Telegram-бота

Секреты НЕ хранятся ни в скрипте, ни в git. На сервере создайте отдельный
файл `/home/archi/dlai/backup.env` рядом со скриптом:

```bash
# 1. На сервере создайте файл с токенами
cat > /home/archi/dlai/backup.env <<'EOF'
TG_BOT_TOKEN=1234567890:AA...ваш_токен_от_BotFather
TG_CHAT_ID=123456789
EOF

# 2. Закройте от чужих глаз (обязательно)
chmod 600 /home/archi/dlai/backup.env
```

- `TG_BOT_TOKEN` выдаёт [@BotFather](https://t.me/BotFather) командой
  `/newbot` (или возьмите существующий бота командой `/mybots`).
- `TG_CHAT_ID` — числовой id чата, куда складывать бэкапы. Узнать его
  можно так: напишите что-нибудь боту в нужном чате, затем откройте в
  браузере `https://api.telegram.org/bot<TG_BOT_TOKEN>/getUpdates` и
  найдите `"chat":{"id":` в ответе.

### Запустить бэкап

```bash
# Юнит запускается от пользователя (без sudo); скопируйте его в user-системд:
mkdir -p ~/.config/systemd/user
cp scripts/systemd/dlai-backup.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now dlai-backup.service

# Логи живого демона:
journalctl --user -u dlai-backup -f
# либо tail файла бэкапов:
tail -f backups/backup.log
```

### Разовый бэкап (проверка, что токен работает)

Не ждём понедельника — делаем бэкап прямо сейчас:

```bash
MAX_BACKUPS=99 /home/archi/dlai/scripts/backup_runner.sh --now
```

В Telegram должны прийти текстовое сообщение и файл `.sql.gz` из бэкапов. Если в
`backups/backup.log` появилось `FATAL: TG_BOT_TOKEN/TG_CHAT_ID не найдены` —
проверьте, что создан `/home/archi/dlai/backup.env` и права `chmod 600`.

Заметка: `api.telegram.org` с этого сервера доступен только через прокси
(см. `EnvironmentFile=/etc/environment` в юните). Если Telegram-этап падает,
сначала проверьте переменные прокси в `/etc/environment`.

---

## 9. Перенос БД на другой сервер (портирование)

Переносим **логическим дампом** `pg_dump` → `psql`: он не зависит от устройства
volume и переезжает между одинаковыми версиями PostgreSQL (в проекте
`postgres:14`). Копировать каталог `postgres_data` целиком не надо — на живом
сервере он неконсистентен, а роли и владельцы объектов всё равно другие.

### 1. Снять свежий дамп на старом сервере

```bash
# тот же формат, что у еженедельного демона: backups/dl_ai_db_<UTC>.sql.gz
MAX_BACKUPS=99 /home/archi/dlai/scripts/backup_runner.sh --now
ls -lh /home/archi/dlai/backups/dl_ai_db_*.sql.gz | tail -1
```

Если бэкап-демон ещё не настроен, дамп снимается вручную (`DB_USER`/`DB_NAME`
из `.env`, в примере — `vlad`/`dl_ai`):

```bash
docker exec dl_ai_db pg_dump -U vlad -d dl_ai --no-owner --no-acl \
  | gzip > dl_ai_db_$(date -u +%Y%m%d_%H%M%S).sql.gz
```

### 2. Перенести файл и поднять проект на новом сервере

Скопируйте архив на новый сервер (`scp`/`rsync`) и разверните проект по
разделам 1–4. Перед восстановлением остановите всё, что пишет в БД, иначе в
неё попадут новые записи:

```bash
cd /home/archi/dlai
docker compose --env-file .env stop web scheduler arm-worker check-ai-worker prompt-lab-worker
```

### 3. Залить дамп в чистую БД

Дамп не содержит `CREATE DATABASE`, поэтому базу пересоздаём и заливаем в неё.
`WITH (FORCE)` (PostgreSQL 13+) закрывает оставшиеся соединения:

```bash
docker compose --env-file .env exec -T db \
  psql -U vlad -d postgres -c 'DROP DATABASE IF EXISTS dl_ai WITH (FORCE);'
docker compose --env-file .env exec -T db \
  psql -U vlad -d postgres -c 'CREATE DATABASE dl_ai OWNER vlad;'

gunzip -c dl_ai_db_YYYYMMDD_HHMMSS.sql.gz \
  | docker compose --env-file .env exec -T db \
      psql -U vlad -d dl_ai -v ON_ERROR_STOP=1
```

`ON_ERROR_STOP=1` обязателен: без него `psql` продолжит после первой ошибки и
вы получите частично восстановленную базу, не заметив этого.

### 4. Поднять приложение и проверить

```bash
docker compose --env-file .env up -d
# схема должна совпасть с кодом: миграции догонят дамп, ошибок быть не должно
docker compose --env-file .env exec -T web python manage.py migrate --noinput
docker compose --env-file .env exec -T web python manage.py showmigrations ai | tail -5
```

Проверьте `/health` и вход в админку: таски, промпты, пользователи и
`UpdateLog` должны быть на месте. Если код новее дампа — `migrate` догонит
схему; если старее — обновите код до той же ревизии, что была на старом
сервере.

> Старый сервер после переноса остановите или переведите в read-only, чтобы
> в двух базах не начали появляться разные данные.

---

## Для разработчиков

Полная техническая документация находится в [`docs/Документация для разработчика.md`](docs/Документация%20для%20разработчика.md). Общая инструкция для разработчиков — в [`docs/DOCX.md`](docs/DOCX.md#инструкция-для-разработчика).

### Локальный запуск без Docker

Требования: Python 3.11+, PostgreSQL 14+.

```bash
cp .env.example .env
# Установите DB_HOST=127.0.0.1 и параметры базы в .env
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python manage.py migrate
python manage.py runserver 0.0.0.0:8000
```

Приложение будет доступно на `http://127.0.0.1:8000/ai/...`.

### Локальный запуск в Docker

```bash
cp .env.example .env
# Установите DB_HOST=db и остальные параметры в .env
# REDIS_URL уже прописан как redis://redis:6379/1 в .env.example
docker compose --env-file .env up -d --build
docker compose --env-file .env exec -T web python manage.py migrate
docker compose --env-file .env exec -T web python manage.py collectstatic --noinput
docker compose exec -T redis redis-cli ping
```

### Тестирование и проверки

```bash
python manage.py test ai
python manage.py check
python manage.py makemigrations --check
python manage.py collectstatic --noinput
```

### Git workflow

- Каждый разработчик работает в отдельной ветке, названной по фамилии.
- По готовности открывается Pull Request в `main`.
- Перед PR убедитесь, что тесты проходят и документация обновлена.
