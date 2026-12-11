"""Страница «Перенос БД» — установка/обновление локальной базы из дампа.

Кнопка повторяет шаги из документа «Обмен БД между машинами» («SWAP - DB»),
но без ручных docker-команд:

  1. Дамп (.sql или .sql.gz) кладётся в общую папку db_import/ — она лежит
     в проекте, а проект примонтирован в контейнер как /app, поэтому путь
     одинаковый на ПК и в приложении.
  2. «Установить БД» создаёт временную базу <work>_restore_<ts>, заливает
     туда файл и считает таблицы.
  3. Если таблицы есть — рабочая база переименовывается в <work>_old_<ts>,
     временная получает рабочее имя. Старую базу можно удалить галочкой.

Почему так, а не `docker compose down` + удаление тома: у контейнера web нет
доступа к docker-сокету, поэтому пересоздать том из приложения нельзя.
Переименование баз даёт тот же результат, а данные не теряются: старая база
остаётся под именем <work>_old_<ts>.

Заливка идёт через psycopg2 (он уже есть в образе), а не через psql: в образе
нет клиента postgres, а COPY-блоки plain-дампа psycopg2 заливает через
copy_expert. Формат `pg_dump -Fc` (binary) не поддерживается — нужен plain SQL.

Только локальная разработка: включение через DEBUG или DB_TRANSFER_ENABLED=1.
Вход — только суперюзер.
"""

from __future__ import annotations

import gzip
import io
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

from django.conf import settings
from django.http import HttpResponseForbidden
from django.shortcuts import render

from .permissions import is_superuser_user
from .site import ai_admin_site

#: Допустимое имя базы: без кавычек и пробелов, чтобы имя можно было
#: безопасно подставить в SQL в двойных кавычках.
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: Сколько файлов показывать в списке папки импорта.
_MAX_LISTED = 20

#: Ограничение на длину текста ошибки для страницы.
_MAX_ERROR = 4000

#: Сколько SQL копить перед отправкой в базу (порция обычных запросов).
_CHUNK_LIMIT = 1_000_000

#: Имя файла дампа, который кнопка «Забрать с ВМ» кладёт в папку обмена.
_PULL_NAME_RE = re.compile(r"^[A-Za-z0-9_.:\-]{1,120}$")

_PG_DUMP_MISSING = (
    "pg_dump не найден в контейнере. Пересоберите образ: "
    "docker compose build web (в Dockerfile добавлен postgresql-client)."
)

#: Подсказки к типовым ошибкам pg_dump: сырой текст psql понятен не всем.
_CONNECT_HINTS = (
    (
        "password authentication failed",
        "Неверный пароль. Проверьте пароль пользователя ВМ (он не связан с паролем админки).",
    ),
    (
        "timeout expired",
        "Нет связи с базой ВМ. Нужен VPN или сеть университета, затем повторите.",
    ),
    (
        "could not connect",
        "Нет связи с базой ВМ. Нужен VPN или сеть университета, затем повторите.",
    ),
    (
        "no route to host",
        "Нет маршрута до базы ВМ. Нужен VPN или сеть университета.",
    ),
    (
        "connection refused",
        "Порт закрыт или база не слушает этот адрес. Проверьте хост и порт.",
    ),
    (
        "could not translate host name",
        "Неверный адрес базы. Проверьте поле «Хост ВМ».",
    ),
    (
        "no pg_hba.conf entry",
        "База ВМ не пускает ваш адрес: его нет в списке разрешённых (pg_hba.conf). "
        "Попросите администратора ВМ добавить ваш адрес или сделайте дамп на самой ВМ.",
    ),
)


def _error_hint(text: str) -> str:
    """Короткая подсказка к ошибке pg_dump (пустая, если ошибка незнакомая)."""
    low = (text or "").lower()
    for needle, hint in _CONNECT_HINTS:
        if needle in low:
            return hint
    return ""


_CUSTOM_FORMAT_ERROR = (
    "Файл в формате pg_dump -Fc (binary) — он не подходит. "
    "Нужен plain SQL: pg_dump -h <host> -U <user> -d <db> > backup.sql"
)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def db_transfer_enabled() -> bool:
    """Перенос включён только на локальной машине (по умолчанию — при DEBUG)."""
    return _env_bool("DB_TRANSFER_ENABLED", default=bool(getattr(settings, "DEBUG", False)))


def can_access_db_transfer(request) -> bool:
    """Страница видна суперюзеру и только когда перенос разрешён."""
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return False
    return db_transfer_enabled() and is_superuser_user(user)


def import_dir() -> Path:
    """Общая папка с дампами (в контейнере это /app/db_import)."""
    raw = os.getenv("DB_IMPORT_DIR") or ""
    if raw:
        return Path(raw)
    return Path(settings.BASE_DIR) / "db_import"


def _engine_is_postgres() -> bool:
    engine = (settings.DATABASES.get("default", {}) or {}).get("ENGINE", "")
    return "postgresql" in str(engine)


def _db_params() -> dict:
    db = settings.DATABASES.get("default", {}) or {}
    return {
        "host": str(db.get("HOST") or ""),
        "port": str(db.get("PORT") or ""),
        "user": str(db.get("USER") or ""),
        "password": str(db.get("PASSWORD") or ""),
        "name": str(db.get("NAME") or ""),
    }


def _connect(params: dict, database: str):
    """Новое соединение с базой ``database`` (autocommit ставит вызывающий)."""
    import psycopg2

    return psycopg2.connect(
        dbname=database,
        user=params["user"] or None,
        password=params["password"] or None,
        host=params["host"] or None,
        port=params["port"] or None,
        connect_timeout=10,
    )


def _run_sql(params: dict, database: str, sql: str) -> tuple[bool, str]:
    """Выполнить один SQL-запрос отдельным соединением."""
    try:
        conn = _connect(params, database)
    except Exception as exc:  # noqa: BLE001 - текст ошибки идёт на страницу
        return False, f"Нет подключения к базе {database}: {exc}"
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(sql)
        return True, ""
    except Exception as exc:  # noqa: BLE001
        return False, str(exc).strip()[:_MAX_ERROR]
    finally:
        conn.close()


def _scalar(params: dict, database: str, sql: str):
    """Вернуть первое значение запроса: (ok, value | текст ошибки)."""
    try:
        conn = _connect(params, database)
    except Exception as exc:  # noqa: BLE001
        return False, f"Нет подключения к базе {database}: {exc}"
    try:
        conn.autocommit = True
        with conn.cursor() as cur:
            cur.execute(sql)
            row = cur.fetchone()
        return True, (row[0] if row else None)
    except Exception as exc:  # noqa: BLE001
        return False, str(exc).strip()[:_MAX_ERROR]
    finally:
        conn.close()


def _detect_format(source: Path) -> str:
    """plain | gzip | custom — по магическим байтам, а не по расширению."""
    try:
        with open(source, "rb") as fh:
            head = fh.read(6)
        if head[:2] == b"\x1f\x8b":
            with gzip.open(source, "rb") as gz:
                return "custom" if gz.read(6).startswith(b"PGDMP") else "gzip"
        return "custom" if head.startswith(b"PGDMP") else "plain"
    except OSError as exc:
        return f"error:{exc}"


def _has_sql(sql: str) -> bool:
    """Есть ли в куске дампа хоть один запрос (а не только комментарии).

    pg_dump вставляет между COPY-блоками шапки вида «-- Name: ...; Type: ...».
    psycopg2 на куске из одних комментариев падает с «can't execute an empty
    query», поэтому такие куски пропускаем.
    """
    for line in sql.splitlines():
        stripped = line.strip()
        if stripped and not stripped.startswith("--"):
            return True
    return False


def _open_dump(source: Path, kind: str):
    if kind == "gzip":
        return gzip.open(source, "rt", encoding="utf-8", errors="replace")
    return open(source, "rt", encoding="utf-8", errors="replace")


def _restore_file(params: dict, database: str, source: Path) -> tuple[bool, str]:
    """Залить plain-дамп (или .sql.gz) в базу ``database``.

    COPY-блоки plain-дампа идут через copy_expert, остальные запросы —
    порциями по _CHUNK_LIMIT байт. psql в образе нет, поэтому всё делает
    psycopg2. Ошибка возвращается текстом — её показывает страница.
    """
    kind = _detect_format(source)
    if kind.startswith("error:"):
        return False, kind[len("error:"):]
    if kind == "custom":
        return False, _CUSTOM_FORMAT_ERROR
    try:
        conn = _connect(params, database)
    except Exception as exc:  # noqa: BLE001
        return False, f"Нет подключения к базе {database}: {exc}"

    buffer: list[str] = []
    buffer_len = 0
    copy_stmt: str | None = None
    copy_rows: list[str] = []
    copy_blocks = 0

    def flush() -> None:
        nonlocal buffer, buffer_len
        sql = "".join(buffer).strip()
        buffer, buffer_len = [], 0
        if sql and _has_sql(sql):
            cur.execute(sql)

    try:
        conn.autocommit = True
        cur = conn.cursor()
        with _open_dump(source, kind) as src:
            for line in src:
                if copy_stmt is None:
                    stripped = line.strip()
                    if stripped.startswith("COPY ") and stripped.endswith("FROM stdin;"):
                        flush()
                        copy_stmt = stripped
                        copy_rows = []
                        copy_blocks += 1
                    elif stripped.startswith("\\"):
                        # psql-метакоманды (\restrict, \connect и т.п.) — не SQL.
                        continue
                    else:
                        buffer.append(line)
                        buffer_len += len(line)
                        if buffer_len >= _CHUNK_LIMIT:
                            flush()
                elif line.rstrip() == "\\.":
                    cur.copy_expert(copy_stmt, io.StringIO("".join(copy_rows)))
                    copy_stmt, copy_rows = None, []
                else:
                    copy_rows.append(line)
        if copy_stmt is not None:
            return False, "Дамп обрывается на COPY-блоке: файл неполный."
        flush()
        return True, f"Загружено COPY-блоков: {copy_blocks}"
    except Exception as exc:  # noqa: BLE001
        return False, str(exc).strip()[:_MAX_ERROR]
    finally:
        conn.close()


def _clipboard_names(folder: Path) -> str:
    """Подсказка в ошибке: какие дампы уже лежат в папке импорта."""
    names = [item["name"] for item in _list_files(folder)[:3]]
    if not names:
        return "В папке пока нет файлов .sql или .sql.gz — положите туда дамп."
    return "Сейчас в папке: " + ", ".join(names) + "."


def _check_size(path: Path) -> tuple[Path | None, str]:
    """Пустой файл — это не дамп: говорим об этом сразу, до заливки."""
    try:
        size = path.stat().st_size
    except OSError as exc:
        return None, f"Не удалось прочитать файл: {exc}"
    if size == 0:
        return None, (
            f"Файл {path.name} пустой (0 байт) — в нём нет дампа. "
            "Положите настоящий дамп или используйте блок «Забрать с ВМ и установить»."
        )
    return path, ""


def _resolve_path(folder: Path, raw: str) -> tuple[Path | None, str]:
    """Проверить путь: файл .sql/.sql.gz строго внутри папки импорта.

    В поле часто вставляют полный путь Windows или саму папку. Поэтому путь
    нормализуется (кавычки, обратные слэши), а если файла по такому пути нет —
    берётся имя файла и ищется в папке импорта: она одна и та же на ПК и в
    контейнере.
    """
    raw = (raw or "").strip().strip('"').strip("'").strip()
    if not raw:
        return None, "Укажите имя файла дампа, например backup.sql. " + _clipboard_names(folder)
    normalized = raw.replace("\\", "/")
    try:
        root = folder.resolve()
    except OSError as exc:
        return None, f"Не удалось разобрать путь к папке импорта: {exc}"

    name = Path(normalized).name
    direct = Path(normalized)
    try:
        candidate = direct.resolve() if direct.is_absolute() else (root / normalized).resolve()
    except OSError as exc:
        return None, f"Не удалось разобрать путь: {exc}"

    if candidate == root or candidate.is_dir() or name == root.name:
        return None, (
            f"Это папка, а не файл. Впишите имя файла внутри {root}, например "
            "backup.sql. " + _clipboard_names(folder)
        )

    if Path(name).suffix not in {".sql", ".gz"}:
        return None, "Нужен файл дампа .sql или .sql.gz"

    if candidate.is_file() and root in candidate.parents:
        return _check_size(candidate)

    # Путь с ПК (C:\... или db_import\...) в контейнере не существует —
    # берём из него имя файла и ищем его в папке импорта.
    fallback = root / name
    if name and fallback.is_file():
        return _check_size(fallback.resolve())

    if candidate.is_file():
        return None, f"Файл должен лежать в общей папке {root}. " + _clipboard_names(folder)
    return None, f"Файл не найден: {name} в {root}. " + _clipboard_names(folder)


def _human_size(size: int) -> str:
    value = float(size)
    for unit in ("Б", "КБ", "МБ", "ГБ"):
        if value < 1024 or unit == "ГБ":
            return f"{value:.0f} {unit}" if unit == "Б" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} Б"


def _list_files(folder: Path) -> list[dict]:
    """Файлы дампов в папке импорта — самые свежие первыми."""
    try:
        entries = [
            p for p in folder.iterdir()
            if p.is_file() and p.suffix in {".sql", ".gz"}
        ]
    except OSError:
        return []
    entries.sort(key=lambda p: p.stat().st_mtime, reverse=True)
    return [
        {"name": p.name, "size": _human_size(p.stat().st_size)}
        for p in entries[:_MAX_LISTED]
    ]


def source_defaults() -> dict:
    """Предзаполнение полей «Забрать с ВМ» из окружения (.env)."""
    return {
        "host": os.getenv("DB_SOURCE_HOST", ""),
        "port": os.getenv("DB_SOURCE_PORT", "5432"),
        "user": os.getenv("DB_SOURCE_USER", ""),
        "password": os.getenv("DB_SOURCE_PASSWORD", ""),
        "name": os.getenv("DB_SOURCE_NAME", ""),
    }


def _arg_ok(value: str) -> bool:
    """Годится ли значение для аргумента pg_dump (не флаг, без переводов строк)."""
    return bool(value) and not value.startswith("-") and "\n" not in value


def _pull_dump(source: dict, target: Path) -> tuple[bool, str]:
    """Снять дамп внешней базы (ВМ) в файл через pg_dump — тот же шаг, что
    раньше делали руками командой `pg_dump -h ... > backup.sql`."""
    binary = shutil.which("pg_dump")
    if not binary:
        return False, _PG_DUMP_MISSING
    env = dict(os.environ)
    env["PGPASSWORD"] = source.get("password") or ""
    env["PGCONNECT_TIMEOUT"] = "10"
    cmd = [
        binary, "--no-owner", "--no-acl",
        "-h", source["host"], "-p", source.get("port") or "5432",
        "-U", source["user"], "-d", source["name"],
    ]
    try:
        with open(target, "wb") as fh:
            proc = subprocess.run(
                cmd, stdout=fh, stderr=subprocess.PIPE, env=env, timeout=1800
            )
    except subprocess.TimeoutExpired:
        target.unlink(missing_ok=True)
        return False, "pg_dump: превышено время ожидания (30 мин)"
    except OSError as exc:
        target.unlink(missing_ok=True)
        return False, f"pg_dump: {exc}"
    if proc.returncode != 0:
        target.unlink(missing_ok=True)
        err = proc.stderr.decode("utf-8", "replace").strip()[:_MAX_ERROR]
        hint = _error_hint(err)
        return False, (f"{err}\n\n{hint}" if hint else err)
    if not target.is_file() or target.stat().st_size == 0:
        target.unlink(missing_ok=True)
        return False, "pg_dump вернул пустой файл — база не выгрузилась"
    return True, f"{target.name} ({_human_size(target.stat().st_size)})"


def _pull_steps(source: dict, params: dict, folder: Path, delete_old: bool) -> list[dict]:
    """Одна кнопка: дамп с ВМ в файл, затем установка этого файла."""
    if not shutil.which("pg_dump"):
        return [{"step": "Забрать с ВМ", "ok": False, "output": _PG_DUMP_MISSING}]
    for field, label in (("host", "хост"), ("user", "пользователь"), ("name", "база")):
        if not _arg_ok(source.get(field) or ""):
            return [{
                "step": "Забрать с ВМ",
                "ok": False,
                "output": f"Заполните поле «{label}» — без него дамп не снять.",
            }]

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    safe_host = re.sub(r"[^A-Za-z0-9_.-]", "_", source["host"])[:60]
    try:
        folder.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return [{"step": "Забрать с ВМ", "ok": False, "output": f"Папка {folder}: {exc}"}]
    target = folder / f"from_{safe_host}_{stamp}.sql"

    ok, out = _pull_dump(source, target)
    steps = [{
        "step": f"Дамп с {source['host']}:{source.get('port') or '5432'}",
        "ok": ok,
        "output": out,
    }]
    if not ok:
        steps.append({
            "step": "База не переключена",
            "ok": False,
            "output": f"Рабочая база {params['name']} не изменилась.",
        })
        return steps
    steps.extend(_restore_steps(params, target, delete_old))
    return steps


def _restore_steps(params: dict, source: Path, delete_old: bool) -> list[dict]:
    """Все шаги установки дампа. Каждый шаг пишется в общий лог страницы."""
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    work = params["name"]
    temp = f"{work}_restore_{stamp}"
    old = f"{work}_old_{stamp}"
    steps: list[dict] = []

    def add(title: str, ok: bool, output: str = "") -> bool:
        steps.append({"step": title, "ok": ok, "output": (output or "")[:_MAX_ERROR]})
        return ok

    if not (_IDENT_RE.match(work) and _IDENT_RE.match(temp) and _IDENT_RE.match(old)):
        add("Проверка имён баз", False, f"Недопустимое имя базы: {work!r}")
        return steps
    if not params["user"]:
        add("Проверка пользователя базы", False, "В настройках не задан DB_USER")
        return steps

    ok, out = _run_sql(params, "postgres", f'CREATE DATABASE "{temp}";')
    if not add(f"Создана временная база {temp}", ok, out):
        return steps

    ok, out = _restore_file(params, temp, source)
    if not add(f"Дамп залит в {temp} ({source.name})", ok, out):
        add("База не переключена", False, f"Рабочая база {work} не изменилась.")
        return steps

    ok, count = _scalar(
        params,
        temp,
        "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';",
    )
    table_count = count if ok and isinstance(count, int) else 0
    if not add(
        f"Проверка таблиц: {table_count}",
        ok and table_count > 0,
        "" if ok else str(count),
    ):
        add("База не переключена", False, f"Рабочая база {work} не изменилась.")
        return steps

    ok, out = _run_sql(
        params,
        "postgres",
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE datname = '{work}' AND pid <> pg_backend_pid();",
    )
    add("Отключены старые соединения", ok, out)

    ok, out = _run_sql(params, "postgres", f'ALTER DATABASE "{work}" RENAME TO "{old}";')
    if not add(f"Текущая база сохранена как {old}", ok, out):
        return steps

    ok, out = _run_sql(params, "postgres", f'ALTER DATABASE "{temp}" RENAME TO "{work}";')
    if not add(f"База {work} заменена новой", ok, out):
        add("Откат", False, f'Верните прежнюю базу: ALTER DATABASE "{old}" RENAME TO "{work}";')
        return steps

    add(
        "Готово",
        True,
        f"Рабочая база {work} — из файла {source.name}. "
        "Перезапуск контейнеров не нужен: Django переподключится сам. "
        "Если дамп старше кода — выполните docker compose exec web python manage.py migrate.",
    )

    if delete_old:
        ok, out = _run_sql(params, "postgres", f'DROP DATABASE "{old}";')
        add(f"Старая база {old} удалена", ok, out)
    return steps


@ai_admin_site.admin_view
def admin_db_transfer_view(request):
    """Страница «Перенос БД»: форма с путём к дампу + кнопка установки."""
    if not can_access_db_transfer(request):
        return HttpResponseForbidden("Access denied")

    folder = import_dir()
    path_value = ""
    delete_old = False
    result = None
    src = source_defaults()

    if request.method == "POST" and (request.POST.get("action") or "") == "pull":
        for key in ("host", "port", "user", "name"):
            src[key] = (request.POST.get(f"src_{key}") or "").strip()
        src["password"] = request.POST.get("src_password") or ""
        delete_old = request.POST.get("delete_old_pull") == "1"
        if not _engine_is_postgres():
            result = {
                "ok": False,
                "steps": [{
                    "step": "Проверка базы",
                    "ok": False,
                    "output": "Перенос работает только с PostgreSQL.",
                }],
            }
        else:
            steps = _pull_steps(src, _db_params(), folder, delete_old)
            result = {"ok": all(s["ok"] for s in steps), "steps": steps}
        src["password"] = ""
    elif request.method == "POST":
        path_value = (request.POST.get("path") or "").strip()
        delete_old = request.POST.get("delete_old") == "1"
        if not _engine_is_postgres():
            result = {
                "ok": False,
                "steps": [{
                    "step": "Проверка базы",
                    "ok": False,
                    "output": "Перенос работает только с PostgreSQL.",
                }],
            }
        else:
            source, error = _resolve_path(folder, path_value)
            if error:
                result = {
                    "ok": False,
                    "steps": [{"step": "Проверка файла", "ok": False, "output": error}],
                }
            else:
                steps = _restore_steps(_db_params(), source, delete_old)
                result = {"ok": all(s["ok"] for s in steps), "steps": steps}

    db = _db_params()
    context = {
        **ai_admin_site.each_context(request),
        "title": "Перенос БД",
        "opts": None,
        "folder": str(folder),
        "files": _list_files(folder),
        "path_value": path_value,
        "delete_old": delete_old,
        "result": result,
        "db_name": db["name"],
        "db_host": db["host"] or "localhost",
        "src": src,
        "pg_dump_found": bool(shutil.which("pg_dump")),
    }
    return render(request, "admin/ai/db_transfer.html", context)
