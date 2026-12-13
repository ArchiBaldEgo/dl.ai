"""Привязка справочника «Авторы коммитов» к пользователям dl.ai.

GitHub-ник из ``AuthorAlias.nick`` используется авто-мержем, чтобы понять,
что PR открыл тот же человек, который взял таск. Связь хранится явно в
``AuthorAlias.user``; эта команда заполняет её по ФИО для однозначных
совпадений, остальные показывает для ручной правки в админке.

Использование:
    python manage.py link_author_aliases --dry-run
    python manage.py link_author_aliases
"""
import re

from django.contrib.auth import get_user_model
from django.core.management.base import BaseCommand
from django.db import transaction

from ai.models import AuthorAlias
from ai.services.user_directory import display_name_for_user


def _name_key(value: str) -> frozenset[str]:
    """Сравнимый «отпечаток» ФИО: слова без регистра, ё=е, порядок не важен."""
    text = (value or "").casefold().replace("ё", "е")
    words = re.findall(r"[a-zа-я0-9]+", text)
    return frozenset(words)


def _user_name_keys(user) -> set[frozenset[str]]:
    keys = set()
    candidates = [display_name_for_user(user), user.get_full_name()]
    first = (getattr(user, "first_name", "") or "").strip()
    last = (getattr(user, "last_name", "") or "").strip()
    if first or last:
        candidates.append(f"{first} {last}".strip())
        candidates.append(f"{last} {first}".strip())
    account = getattr(user, "external_dl_account", None)
    if account is not None:
        ext_first = (getattr(account, "external_first_name", "") or "").strip()
        ext_last = (getattr(account, "external_last_name", "") or "").strip()
        if ext_first or ext_last:
            candidates.append(f"{ext_first} {ext_last}".strip())
            candidates.append(f"{ext_last} {ext_first}".strip())
    for name in candidates:
        key = _name_key(name)
        if key:
            keys.add(key)
    return keys


class Command(BaseCommand):
    help = "Связывает записи «Авторы коммитов» с пользователями dl.ai по ФИО."

    def add_arguments(self, parser):
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Только показать, что будет связано, ничего не сохранять.",
        )

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        aliases = list(AuthorAlias.objects.filter(user__isnull=True).order_by("id"))
        if not aliases:
            self.stdout.write("Все записи справочника уже привязаны.")
            return

        users = list(
            get_user_model().objects.filter(is_active=True)
            .select_related("external_dl_account")
        )
        by_key: dict[frozenset[str], list] = {}
        for user in users:
            for key in _user_name_keys(user):
                by_key.setdefault(key, []).append(user)

        linked = 0
        ambiguous = []
        unmatched = []
        if dry_run:
            self.stdout.write("Режим --dry-run: изменения не сохраняются.")

        with transaction.atomic():
            for alias in aliases:
                key = _name_key(alias.full_name)
                candidates = (
                    {user.pk: user for user in by_key.get(key, [])}
                    if key else {}
                )
                if len(candidates) == 1:
                    user = next(iter(candidates.values()))
                    linked += 1
                    self.stdout.write(
                        f"  {alias.nick}: «{alias.full_name}» → "
                        f"{display_name_for_user(user)} (id={user.pk})"
                    )
                    if not dry_run:
                        alias.user = user
                        alias.save(update_fields=["user"])
                elif len(candidates) > 1:
                    ambiguous.append((alias, candidates.values()))
                else:
                    unmatched.append(alias)

        if ambiguous:
            self.stdout.write(self.style.WARNING(
                "\nНеоднозначные (нужна ручная привязка):"
            ))
            for alias, candidates in ambiguous:
                names = ", ".join(
                    f"{display_name_for_user(u)} (id={u.pk})" for u in candidates
                )
                self.stdout.write(f"  {alias.nick}: «{alias.full_name}» → {names}")

        if unmatched:
            self.stdout.write(self.style.WARNING("\nНе найдены по ФИО (привяжите вручную):"))
            for alias in unmatched:
                self.stdout.write(f"  {alias.nick}: «{alias.full_name}»")

        linked_label = "Будет связано" if dry_run else "Связано"
        self.stdout.write(
            self.style.SUCCESS(
                f"\n{linked_label}: {linked}; неоднозначных: {len(ambiguous)}; "
                f"не найдено: {len(unmatched)}."
            )
        )
