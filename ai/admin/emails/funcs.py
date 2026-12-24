"""
Функции связанные с работой с email
"""

from ai.models import EmailSubscriptionTypes, UpdateLog, AuthorAlias, canonical_author_map
from ai.integrations.email import (
  get_subscribed_users,
  is_user_subscribed,
  send_email_message_dl,
  get_email_of_user
)
from ai.core.debug import not_debug_only

import logging

logger = logging.getLogger(__name__)


def _dolinsky_email() -> str:
  """Email Долинского из справочника (если задан)."""
  email = get_email_of_user("Долинский Михаил")
  # Если get_email_of_user замокан или записи нет в БД, отсеиваем невалидные значения
  return email if email and "@" in email else ""


def _build_recipients(*emails: str) -> list[str]:
  """Собирает непустые уникальные email-адреса с сохранением порядка."""
  result = []
  for email in emails:
    clean = (email or "").strip()
    if clean and clean not in result:
      result.append(clean)
  return result


# Первые 16 знаков из даты из бд
# EX: "11-09-2026 19:02:15:1020240...."
#  -> "11-09-2026 19:02"
def format_date(raw_date: str) -> str:
  return raw_date[0:16]


@not_debug_only
def send_update_log_email(log: UpdateLog) -> None:
  logging.info("[emails]  send_update_log_email")

  from ai.services.user_directory import display_name_for_user
  # Показываем только ключевые.
  if log.hidden:
    return

  author_name = display_name_for_user(log.author)

  author_map = AuthorAlias.display_map()
  canon = canonical_author_map()
  display_name = author_map.get(
      canon.get(author_name.lower(), log.author) if log.author else author_name,
      log.author,
  )

  fio = " ".join(display_name.split()[:2])
  author_email = get_email_of_user(fio)

  title = "На dl.ai вышло обновление"
  text = f"""Обновление от {display_name} ({author_email}) [{format_date(str(log.commit_date))}]:
  Название: {log.description}
  Описание: {log.details}
  """

  subscribed_emails = [
      get_email_of_user(u)
      for u in get_subscribed_users(EmailSubscriptionTypes.UPDATE_REPORT)
  ]
  recipients = _build_recipients(*subscribed_emails, _dolinsky_email())

  if recipients:
    send_email_message_dl(recipients, title, text)


@not_debug_only
def send_tasks_notifications() -> None:
  """
    Отправляет каждому разработчику и копию Долинскому сообщение.
    В сообщении содержится напоминание о заданиях взятых разработчиком
  """
  from ai.models import AIDevTask
  from itertools import groupby
  from operator import attrgetter
  from ai.admin.tasks import _claimant_display

  logging.info("[emails]  send_tasks_notifications")

  tasks_taken = (
      AIDevTask.objects
      .filter(closed_at__isnull=True, taken_by__isnull=False)
      .select_related("taken_by")
      .order_by("taken_by_id", "kind", "priority_no", "-created_at", "-id")
  )

  for _, developer_tasks in groupby(tasks_taken, key=attrgetter("taken_by_id")):
    try:
      tasks = list(developer_tasks)
      developer = tasks[0].taken_by

      # Если не подписан -> не высылаем
      if not is_user_subscribed(developer, EmailSubscriptionTypes.WEEKLY_TASKS_REPORT):
        continue

      email_subject = "Еженедельное напоминание о незакрытых заданиях"
      email_text = f"У вас ({_claimant_display(developer)}) есть незакрытые задачи:"
      for task_counter, task in enumerate(tasks, start=1):
        email_text += f"\n{task_counter}. {task.title} ({format_date(str(task.taken_at))}). \n\t{task.description}\n"

      developer_email = get_email_of_user(developer)
      recipients = _build_recipients(_dolinsky_email(), developer_email)

      if recipients:
        send_email_message_dl(recipients, email_subject, email_text)

    except Exception as e:
      logger.exception(e)


@not_debug_only
def send_task_assign_notification(task, assigned_to, assigned_by) -> None:
  from ai.integrations.email import send_email_message_dl, get_email_of_user
  from ai.services.user_directory import display_name_for_user
  from ai.admin.tasks import _claimant_display

  # не подписан -> не высылаем (return)
  assignee_email = get_email_of_user(assigned_to)
  if not is_user_subscribed(assignee_email, EmailSubscriptionTypes.TASK_ASSIGN):
    return

  email_subject = "Вам выдали задачу"
  email_text = f"""{_claimant_display(assigned_to)}, {display_name_for_user(assigned_by)} поручил вам задачу:
  \t{task.title} [{task.kind}]({task.estimate})
  {task.description}
  """

  recipients = _build_recipients(_dolinsky_email(), assignee_email)
  if recipients:
    send_email_message_dl(recipients, email_subject, email_text)