"""Сопоставление PR из GitHub с таском на доске «Таски».

Канонический владелец правила «автор PR + заголовок PR → активный таск,
взятый этим же человеком». Вызывается из ``ai.views.github_pr_verdict_view``
(машинный вызов из GitHub Actions), поэтому никаких побочных эффектов и
никакой отдачи чужих тасков: только вердикт и причина для комментария в PR.

Связь GitHub-ника с человеком — явная: ``AuthorAlias.user`` (справочник
«Авторы коммитов»). Угадывание по ФИО здесь не используется: ошибка при
авто-мерже дороже, чем один раз заполненное поле в админке.
"""
from dataclasses import dataclass

from ..models import AIDevTask, AuthorAlias
from .user_directory import display_name_for_user


@dataclass(frozen=True)
class PrTaskVerdict:
    """Результат проверки PR. ``reason`` — готовый текст для PR-комментария."""

    allowed: bool
    reason: str = ""
    task_id: int | None = None
    assignee: str = ""


def _clean_login(value: str) -> str:
    return (value or "").strip().lstrip("@")


def match_pr_to_task(*, author_login: str, title: str) -> PrTaskVerdict:
    """Можно ли автоматически мержить PR ``author_login`` с заголовком ``title``.

    Правила (в порядке проверки):
    1. ник автора есть в справочнике «Авторы коммитов»;
    2. у записи справочника указан пользователь dl.ai;
    3. существует ровно один незакрытый таск с точным названием ``title``,
       взятый этим пользователем.
    """
    login = _clean_login(author_login)
    pr_title = (title or "").strip()
    if not login or not pr_title:
        return PrTaskVerdict(False, "Не удалось определить автора или название PR.")

    aliases = list(AuthorAlias.objects.filter(nick__iexact=login)[:2])
    if not aliases:
        return PrTaskVerdict(
            False,
            f"GitHub-ник «{login}» не найден в справочнике «Авторы коммитов». "
            "Добавьте ник и привяжите его к пользователю dl.ai.",
        )
    if len(aliases) > 1:
        return PrTaskVerdict(
            False,
            f"В справочнике «Авторы коммитов» несколько записей для ника "
            f"«{login}». Оставьте одну (регистр ника не важен) и повторите.",
        )
    alias = aliases[0]
    if alias.user_id is None:
        return PrTaskVerdict(
            False,
            f"В справочнике «Авторы коммитов» запись «{alias.nick}» не привязана "
            "к пользователю dl.ai. Привяжите пользователя в админке.",
        )

    tasks = list(
        AIDevTask.objects.filter(
            title=pr_title,
            taken_by_id=alias.user_id,
            closed_at__isnull=True,
        ).select_related("taken_by__external_dl_account")
    )
    if not tasks:
        return PrTaskVerdict(
            False,
            f"Нет активного таска «{pr_title}», взятого этим человеком. "
            "Проверьте название PR (оно должно точно совпадать с таском) "
            "и что таск не закрыт.",
        )
    if len(tasks) > 1:
        return PrTaskVerdict(
            False,
            f"Найдено несколько активных тасков «{pr_title}», взятых этим "
            "человеком. Авто-мерж неоднозначен — нужен ручной мерж.",
        )

    task = tasks[0]
    return PrTaskVerdict(
        True,
        "",
        task_id=task.pk,
        assignee=display_name_for_user(task.taken_by),
    )


def author_label_for_login(author_login: str) -> str:
    """ФИО (группа) автора PR по GitHub-нику из справочника «Авторы коммитов».

    Если ник не найден или неоднозначен — отдаём сам ник: письмо всё равно
    должно уйти, а угадывать человека по неполному справочнику нельзя.
    """
    login = _clean_login(author_login)
    if not login:
        return ""
    aliases = list(AuthorAlias.objects.filter(nick__iexact=login)[:2])
    if len(aliases) == 1:
        return aliases[0].display_label
    return login
