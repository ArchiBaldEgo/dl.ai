# ai/integrations/email.py
"""
Layer взаимодействия с почтой
"""
import os
import smtplib
import logging

from ai.models import UserToEmailDictionary, EmailSubscriptions

from email.mime.text import MIMEText

logger = logging.getLogger(__name__)

# Корпоративный Exchange (ex13.gsu.by:587, STARTTLS). Внешние SMTP-порты
# (465/587 на Internet) в сети закрыты, поэтому Gmail/SOCKS недоступен.
SMTP_HOST = os.getenv("DL_EMAIL_SMTP_HOST", "ex13.gsu.by")
SMTP_PORT = int(os.getenv("DL_EMAIL_SMTP_PORT", "587"))

DL_EMAIL = os.getenv("DL_EMAIL_BOT_USERNAME")
DL_EMAIL_PASSWORD = os.getenv("DL_EMAIL_BOT_PASSWORD")

def send_email_message_dl(to_emails: list[str], msg_subject: str, msg_body: str):
    send_email_message(DL_EMAIL, DL_EMAIL_PASSWORD, to_emails, msg_subject, msg_body)


def send_email_message(auth_email: str, auth_email_password: str,
                       to_emails: list[str], msg_subject: str, msg_body: str):
    # Пустые адреса (нет TEST_EMAIL / нет записи в справочнике) отбрасываем:
    # иначе SMTP падает на NoneType/пустой строке и письмо не уходит вообще.
    # Кортежи/списки в адресах (случайная запятая после вызова get_email_of_user)
    # разворачиваем — иначе ", ".join падает на «expected str instance».
    # Получатели — только из явного списка вызова; отладочный хардкод
    # «Беспалов Егор» убран, иначе каждое письмо (включая уведомления CI)
    # уходило к постороннему адресату.
    recipients: list[str] = []
    for addr in to_emails:
        if isinstance(addr, (list, tuple)):
            recipients.extend(a for a in addr if isinstance(a, str) and a)
        elif isinstance(addr, str) and addr:
            recipients.append(addr)
    # Битые адреса (пустая строка уже отсеяна, но «слово без @» пройдёт дальше)
    # тоже не отправляем: Exchange отвергает их целиком, и письмо не доходит
    # ни одному получателю.
    valid = [a for a in recipients if "@" in a and not a.startswith("@") and not a.endswith("@")]
    # FOR TESTS UNCOMMENT
    TESTMSG = f"""\n# <--- EMAIL --->
    ({auth_email}->{", ".join(valid)})
    \t{msg_subject}
    {msg_body}
    
    # <--- EMAIL --->
    """
    logger.info(TESTMSG)
    logger.info("[email]  ---> Email send")
    logger.info(f"\t recipients=\"{", ".join(valid)}\"")
    if len(valid) != len(recipients):
        logger.warning(f"---[email] отброшены некорректные адреса: {[a for a in recipients if a not in valid]}")
    recipients = valid
    if not recipients:
        logger.warning("---> Email skipped: empty recipient list")
        return

    msg = MIMEText(msg_body, 'plain', 'utf-8')
    msg['Subject'] = msg_subject
    msg['From'] = auth_email
    msg['To'] = ", ".join(recipients)


    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=15) as server:
            server.ehlo()
            server.starttls()
            server.ehlo()
            # Exchange принимает AUTH по UPN (dlaibot@gsu.by), а не по
            # DOMAIN\user — важно для ящика-бота.
            server.login(auth_email, auth_email_password)
            server.sendmail(auth_email, recipients, msg.as_string())

    except Exception as e:
        logger.exception(f"Сбой при отправке почты: {e}")


def get_email_of_user(user) -> str:
    """
    Словарь: user -> email: str
    """
    from ai.services.user_directory import display_name_for_user
    # user может быть строкой («Фамилия Имя») или объектом пользователя.
    name = user if isinstance(user, str) else display_name_for_user(user)
    name = (name or "").strip()
    if not name:
        return ""
    email = UserToEmailDictionary.objects.filter(user=name).values_list("email", flat=True).first() or ""

    return email

def get_subscribed_users(subscription_type: str) -> list[str]:
  """ Возвращает список ФИО ("Фамилия Имя") пользователей,
  подписанных на указанный вид рассылки.
  
  EX: get_subscribed_users(EmailSubscriptionTypes.UPDATE_REPORT)
  -> ["Долинский Михаил", "Гурьянов Вадим", "Беспалов Егор", ...]
  """
  if not subscription_type:
      return []

  return list(
      EmailSubscriptions.objects.filter(subscription_type=subscription_type)
      .values_list("user", flat=True)
      .order_by("user")
  )

def is_user_subscribed(user_or_email: str, subscription_type: str) -> bool:
    """
    Проверяет, подписан ли пользователь на указанный вид рассылки.
    По умолчанию (если записи в БД нет) возвращает True.
    """
    if not subscription_type:
        return True

    user_name = user_or_email.strip()
    # Если передан email, пытаемся найти ФИО в справочнике
    if "@" in user_name:
        user_name = (
            UserToEmailDictionary.objects.filter(email=user_name)
            .values_list("user", flat=True)
            .first()
            or ""
        )

    if not user_name:
        return False

    sub = EmailSubscriptions.objects.filter(
        user=user_name, subscription_type=subscription_type
    ).first()

    # Подписка хранится самим фактом строки (чекбоксы админки создают/удаляют
    # строку); поля is_subscribed у модели нет.
    return sub is not None
