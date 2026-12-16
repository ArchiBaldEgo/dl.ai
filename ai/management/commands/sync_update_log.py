"""Синхронизация таблицы UpdateLog с коммитами из git.

Использование:
    python manage.py sync_update_log          # импортировать все новые коммиты
    python manage.py sync_update_log --rebuild  # пересоздать таблицу с нуля
    python manage.py sync_update_log --interactive  # консольный отбор коммитов
    python manage.py sync_update_log --backfill-details  # описания PR для старых

Читает git log из текущей ветки (main) без merge-коммитов (--no-merges),
преобразует английские коммит-сообщения в русские описания и сохраняет в БД.
Авторы пишутся сырыми никами (%an); ФИО/группа отображаются на странице
«Обновления» через справочник AuthorAlias.

Тело коммита сохраняется в ``UpdateLog.details`` и показывается в модалке
«Обновлений». Для squash-мержа гейт кладёт туда описание PR; если тела нет
(старые записи, обычные коммиты), описание PR пробует достать GitHub API
(токен — необязательный ``GITHUB_API_TOKEN``).

В режиме --interactive (хуки post-merge/pre-push) новые коммиты выводятся
списком и запрашивается выбор: добавить все, перечислить номера или ничего.
НЕвыбранные коммиты пишутся строками с hidden=True (не видны на «Обновлениях»,
но дедуп по хэшу работает и их можно опубликовать позже через UpdateLogAdmin).
Без TTY интерактивный режим ничего не импортирует — выбор сохраняется до
следующего запуска в терминале.
"""

import os
import re
import subprocess
import sys
from datetime import datetime

import requests

from django.core.management.base import BaseCommand
from ai.models import AuthorNickCanonical, UpdateLog, canonical_author, invalidate_canonical_author_cache

# Разделители git log: тело коммита/PR содержит переводы строк и может
# содержать «|», поэтому поля и записи разделяем управляющими символами.
_FIELD_SEP = "\x1f"
_RECORD_SEP = "\x1e"

_GITHUB_URL_RE = re.compile(r"github\.com[:/]+([^/\s]+/[^/\s]+?)(?:\.git)?/?$")


def _git_log():
    """Возвращает список коммитов:

    ``(short_hash, full_hash, date, author, subject, body)``.

    ``body`` — тело коммита (для squash-мержа гейт кладёт туда описание PR).
    Date конвертируется в Московский часовой пояс (Europe/Moscow).
    """
    env = dict(os.environ, TZ="Europe/Moscow")
    # В Docker-контейнере репозиторий примонтирован с хоста (volume `.: /app`)
    # и принадлежит другому uid — git блокирует его как «dubious ownership»
    # (exit 128). safe.directory=* отключает эту проверку для текущего вызова,
    # не трогая глобальный git-конфиг контейнера (который бы слетел при
    # пересоздании контейнера). subprocess.run вызывает git списком без shell,
    # поэтому '*' передаётся буквально (без glob-раскрытия).
    try:
        result = subprocess.run(
            ["git", "-c", "safe.directory=*", "log", "--no-merges",
             "--pretty=format:"
             f"%h{_FIELD_SEP}%H{_FIELD_SEP}%ad{_FIELD_SEP}%an"
             f"{_FIELD_SEP}%s{_FIELD_SEP}%b{_RECORD_SEP}",
             "--date=format:%Y-%m-%d"],
            capture_output=True, text=True, check=True, env=env,
        )
    except subprocess.CalledProcessError as exc:
        # Покажем реальный stderr git'а, а не глухой traceback с одним retcode.
        sys.stderr.write(exc.stderr or "")
        raise
    commits = []
    for record in result.stdout.split(_RECORD_SEP):
        record = record.strip("\r\n")
        if not record:
            continue
        parts = record.split(_FIELD_SEP, 5)
        if len(parts) == 6:
            short, full, date, author, subject, body = parts
            commits.append((
                short.strip(), full.strip(), date.strip(), author.strip(),
                subject, body.strip(),
            ))
    return commits


def _github_repo_slug():
    """``owner/repo`` из remote.origin.url; пустая строка, если это не GitHub."""
    try:
        result = subprocess.run(
            ["git", "-c", "safe.directory=*", "config", "--get",
             "remote.origin.url"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if getattr(result, "returncode", 0) != 0:
        return ""
    match = _GITHUB_URL_RE.search((result.stdout or "").strip())
    return match.group(1) if match else ""


def _resolve_full_hash(ref):
    """Полный SHA по короткому/произвольному ref; пусто, если не разрешился."""
    try:
        result = subprocess.run(
            ["git", "-c", "safe.directory=*", "rev-parse", "--verify",
             f"{ref}^{{commit}}"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return (
        (result.stdout or "").strip()
        if getattr(result, "returncode", 0) == 0 else ""
    )


def _fetch_pr_details(full_hash, repo_slug):
    """Описание первого PR, связанного с коммитом.

    ``""`` — PR найден, но описание пустое (или PR нет); ``None`` — запрос
    не удался (сеть/лимит), и дальнейшие попытки в этом прогоне бессмысленны.
    """
    if not repo_slug or not full_hash:
        return ""
    token = os.getenv("GITHUB_API_TOKEN", "").strip()
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "dlai-update-log",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        response = requests.get(
            f"https://api.github.com/repos/{repo_slug}/commits/{full_hash}/pulls",
            headers=headers,
            timeout=5,
        )
    except requests.RequestException:
        return None
    if response.status_code in (403, 429):
        return None
    if response.status_code == 404:
        return ""
    if not response.ok:
        return None
    try:
        pull_requests = response.json()
    except ValueError:
        return None
    if not isinstance(pull_requests, list):
        return None
    for pr in pull_requests:
        body = (pr.get("body") or "").strip()
        if body:
            return body
    return ""


# Маппинг английских префиксов коммитов на русские описания
_PREFIX_MAP = {
    "feat:": "Нововведение",
    "fix:": "Исправление",
    "chore:": "Обслуживание",
    "docs:": "Документация",
    "test:": "Тесты",
    "refactor:": "Рефакторинг",
    "style:": "Стиль",
    "perf:": "Производительность",
    "ci:": "CI/CD",
    "build:": "Сборка",
    "ux:": "UX улучшение",
}


def _translate_commit_message(msg):
    """Преобразует английское commit-сообщение в русское описание."""
    lower = msg.lower()
    for prefix, russian in _PREFIX_MAP.items():
        if lower.startswith(prefix):
            rest = msg[len(prefix):].strip()
            return f"{russian}: {rest}"
    # Если нет стандартного префикса — возвращаем как есть
    return msg


def _parse_selection(answer, total):
    """Разбирает ответ пользователя на выбор добавляемых коммитов.

    "" → пустое множество (ничего); "a"/"A"/"все" → все номера;
    "1,3-5" → {1, 3, 4, 5}. Любой мусор/вне диапазона → None (повторный запрос).
    """
    answer = (answer or "").strip().lower()
    if not answer:
        return set()
    if answer in ("a", "все"):
        return set(range(1, total + 1))
    selected = set()
    for token in answer.split(","):
        token = token.strip()
        if not token:
            continue
        if "-" in token:
            bounds = token.split("-", 1)
            try:
                start, end = int(bounds[0]), int(bounds[1])
            except ValueError:
                return None
            if start < 1 or end > total or start > end:
                return None
            selected.update(range(start, end + 1))
            continue
        try:
            number = int(token)
        except ValueError:
            return None
        if number < 1 or number > total:
            return None
        selected.add(number)
    return selected


def _new_commits(commits):
    """Фильтрует список git-коммитов до ещё не сохранённых."""
    existing_hashes = set(
        UpdateLog.objects.exclude(commit_hash="").values_list("commit_hash", flat=True)
    )
    return [c for c in commits if c[0] not in existing_hashes]


def _create_rows(new_commits, selected_numbers, fetch_details=True):
    """Пишет коммиты: выбранные — видимо, остальные — скрыто.

    selected_numbers — множество номеров коммитов, которые делают видимыми;
    None значит «ничего не выбрано» (все — hidden=True). Не выбранные коммиты
    сохраняются скрытыми (дедуп по хэшу; публикация — через UpdateLogAdmin).

    ``details`` — тело коммита (у squash-мержа это описание PR). Если тело
    пустое, пробуем достать описание PR из GitHub API; при недоступности API
    просто продолжаем без описаний.
    """
    if selected_numbers is None:
        selected_numbers = set()
    added = hidden = 0
    repo_slug = None
    can_fetch = fetch_details
    # Коммиты идут от новых к старым — сохраняем в том же порядке
    for index, (commit_hash, full_hash, date_str, author, message, body) in enumerate(new_commits, 1):
        try:
            commit_date = datetime.strptime(date_str, "%Y-%m-%d").date()
        except ValueError:
            # Дату не разобрали — коммит пропускаем целиком (как раньше).
            continue

        if index in selected_numbers:
            is_hidden = False
            added += 1
        else:
            is_hidden = True
            hidden += 1

        details = (body or "").strip()
        if not details and can_fetch:
            if repo_slug is None:
                repo_slug = _github_repo_slug()
                can_fetch = bool(repo_slug)
            if can_fetch:
                fetched = _fetch_pr_details(full_hash, repo_slug)
                if fetched is None:
                    can_fetch = False
                    sys.stderr.write(
                        "GitHub API недоступен — описания PR не подтянуты.\n"
                    )
                else:
                    details = fetched

        description = _translate_commit_message(message)
        UpdateLog.objects.create(
            commit_date=commit_date,
            description=description,
            details=details,
            # «kuzyatmd» и «KuzyaTMD» — один автор: пишем официальное написание.
            author=canonical_author(author),
            commit_hash=commit_hash,
            hidden=is_hidden,
        )
    return added, hidden


class Command(BaseCommand):
    help = "Синхронизация таблицы UpdateLog с git-коммитами"

    def add_arguments(self, parser):
        parser.add_argument(
            "--rebuild",
            action="store_true",
            help="Удалить все записи и пересоздать из git",
        )
        parser.add_argument(
            "--interactive",
            action="store_true",
            help="Выбрать новые коммиты в консоли; невыбранные сохраняются скрытыми",
        )
        parser.add_argument(
            "--fix-authors",
            action="store_true",
            help="Найти ники авторов, отличающиеся только регистром, и привести к канону",
        )
        parser.add_argument(
            "--backfill-details",
            action="store_true",
            help="Подтянуть описания PR из GitHub для уже сохранённых записей",
        )

    def handle(self, *args, **options):
        if options.get("fix_authors"):
            self._fix_authors()
            return

        if options.get("backfill_details"):
            self._backfill_details()
            return

        if options["rebuild"]:
            deleted, _ = UpdateLog.objects.all().delete()
            self.stdout.write(f"Удалено {deleted} старых записей")

        commits = _git_log()
        new_commits = _new_commits(commits)

        if not new_commits:
            self.stdout.write("Новых коммитов нет (всего в git: %d)" % len(commits))
            return

        if options.get("interactive"):
            self._handle_interactive(new_commits, len(commits))
            return

        # Авто-режим (CMD контейнера): импортируем всё.
        added, _hidden = _create_rows(new_commits, set(range(1, len(new_commits) + 1)))
        self.stdout.write(
            self.style.SUCCESS(f"Синхронизировано {added} новых коммитов (всего в git: {len(commits)})")
        )

    def _fix_authors(self):
        """Приводит авторов в UpdateLog к каноническому написанию.

        Два прохода:
        1. явные AuthorNickCanonical — точное написание задано вручную;
        2. остальные ники — если в БД есть варианты, отличающиеся только
           регистром, все сворачиваются в один (приоритет: ник из AuthorAlias,
           иначе первый по алфавиту). Если для варианта есть алиас —
           вариант становится каноном (так «kuzyatmd» → «KuzyaTMD»).
        Две группы с одинаковым именем без учёта регистра, но разными алиасами,
        не сливаются — сообщаем о них отдельно.
        """
        from django.db.models.functions import Lower
        from django.db.models import Count

        explicit = list(AuthorNickCanonical.objects.values_list("nick", flat=True))
        fixed = 0
        for nick in explicit:
            n = UpdateLog.objects.filter(author__iexact=nick).exclude(author=nick).update(author=nick)
            if n:
                self.stdout.write(f"  точный канон «{nick}»: исправлено {n}")
                fixed += n

        rows = (
            UpdateLog.objects.values("author")
            .annotate(n=Count("id"))
            .values_list("author", flat=True)
        )
        groups = {}
        for nick in rows:
            if nick:
                groups.setdefault(nick.lower(), set()).add(nick)

        for key, nicks in groups.items():
            if len(nicks) < 2:
                continue
            target = canonical_author(sorted(nicks)[0])
            # Если канон не определился однозначно (двусмысленность), не трогаем.
            if not target or target.lower() != key:
                self.stdout.write(
                    self.style.WARNING(f"  пропущено (двусмысленно): {sorted(nicks)}")
                )
                continue
            n = UpdateLog.objects.filter(author__in=nicks).exclude(author=target).update(author=target)
            if n:
                self.stdout.write(f"  «{' / '.join(sorted(nicks))}» -> «{target}»: {n}")
                fixed += n

        invalidate_canonical_author_cache()
        self.stdout.write(
            self.style.SUCCESS(f"Исправлено записей: {fixed}")
        )

    def _backfill_details(self):
        """Дозаполняет ``details`` у старых записей описаниями PR из GitHub."""
        repo_slug = _github_repo_slug()
        if not repo_slug:
            self.stderr.write("Не удалось определить GitHub-репозиторий.")
            return

        rows = list(
            UpdateLog.objects.filter(details="")
            .exclude(commit_hash="")
            .order_by("-commit_date", "-id")
        )
        if not rows:
            self.stdout.write("Записей без подробного описания нет.")
            return

        updated = 0
        for row in rows:
            full_hash = _resolve_full_hash(row.commit_hash) or row.commit_hash
            body = _fetch_pr_details(full_hash, repo_slug)
            if body is None:
                self.stderr.write(
                    "GitHub API недоступен (сеть/лимит) — остановлено."
                )
                break
            if body:
                row.details = body
                row.save(update_fields=["details"])
                updated += 1

        self.stdout.write(
            self.style.SUCCESS(
                f"Обновлено описаний: {updated} из {len(rows)}"
            )
        )

    def _handle_interactive(self, new_commits, total_commits):
        """Консольный отбор: показываем новые коммиты, спрашиваем что добавить."""
        # Без терминала выбор невозможен — и ничего не импортируем: коммиты
        # останутся «новыми» и будут предложены при следующем интерактивном запуске.
        if not sys.stdin.isatty():
            self.stdout.write(
                f"Нет TTY — импорт отложен: {len(new_commits)} коммитов будут "
                "предложены при следующем интерактивном запуске"
            )
            return

        self.stdout.write(f"Новых коммитов: {len(new_commits)} (всего в git: {total_commits})")
        for index, (
            commit_hash, full_hash, date_str, author, message, body,
        ) in enumerate(new_commits, 1):
            self.stdout.write(f" {index:>2}) {date_str}  {author}: {message}")

        total = len(new_commits)
        selected = None
        while selected is None:
            answer = input(
                "Добавить в «Обновления»? [a = все / номера через запятую (1,3-5) / "
                "Enter = ничего]: "
            )
            selected = _parse_selection(answer, total)
            if selected is None:
                self.stdout.write("Не разобрал ответ — повторите, например: 1,3-5")

        added, hidden = _create_rows(new_commits, selected)
        self.stdout.write(
            self.style.SUCCESS(
                f"Добавлено {added}, скрыто {hidden} (опубликовать/скрыть записи — UpdateLogAdmin)"
            )
        )