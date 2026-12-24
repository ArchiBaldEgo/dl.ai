"""Additional branch-coverage tests for email admin/integration modules:
ai/admin/emails/view.py, ai/admin/emails/funcs.py, ai/integrations/email.py.
"""

from __future__ import annotations

import contextlib
import io
import os
from datetime import UTC, date, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.middleware import SessionMiddleware
from django.db import IntegrityError
from django.test import RequestFactory, SimpleTestCase, TestCase

from ai.admin.emails import funcs as email_funcs
from ai.admin.emails import view as emails_view
from ai.integrations import email as email_integration
from ai.models import (
    AIDevTask,
    EmailSubscriptions,
    EmailSubscriptionTypes,
    UpdateLog,
    UserToEmailDictionary,
)


class EmailAdminViewTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user = get_user_model().objects.create_superuser(
            username="mail_admin", password="x",
        )

    def _request(self, method="get", data=None, path="/ai/admin/emails/", user=None):
        if method == "get":
            request = self.factory.get(path, data or {})
        else:
            request = self.factory.post(path, data or {})
        SessionMiddleware(lambda r: None).process_request(request)
        MessageMiddleware(lambda r: None).process_request(request)
        request.user = user or self.user
        return request

    def _messages(self, request):
        return [str(message) for message in request._messages]

    def test_get_search_and_subscription_selection(self):
        UserToEmailDictionary.objects.create(user="Петров Иван", email="p@example.com")
        UserToEmailDictionary.objects.create(user="Сидоров Пётр", email="s@example.org")

        request = self._request(data={"q": "example.org"})
        response = emails_view.view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            [row.user for row in response.context_data["rows"]],
            ["Сидоров Пётр"],
        )
        self.assertEqual(response.context_data["filters"], {"q": "example.org"})
        # Нет совпадения с текущим пользователем → первый по алфавиту.
        self.assertEqual(response.context_data["selected_sub_user"], "Петров Иван")

        # Пользователь совпадает с записью в справочнике → выбран он.
        self.user.first_name = "Петров"
        self.user.last_name = "Иван"
        self.user.save(update_fields=["first_name", "last_name"])
        EmailSubscriptions.objects.create(
            user="Петров Иван",
            subscription_type=EmailSubscriptionTypes.UPDATE_REPORT,
        )
        request = self._request()
        response = emails_view.view(request)
        self.assertEqual(response.context_data["selected_sub_user"], "Петров Иван")
        selected = {
            item["value"]: item["is_subscribed"]
            for item in response.context_data["subscriptions_list"]
        }
        self.assertTrue(selected[EmailSubscriptionTypes.UPDATE_REPORT])
        self.assertFalse(selected[EmailSubscriptionTypes.TASK_ASSIGN])

        # Явный sub_user из query важнее автовыбора.
        request = self._request(data={"sub_user": "Сидоров Пётр"})
        response = emails_view.view(request)
        self.assertEqual(response.context_data["selected_sub_user"], "Сидоров Пётр")

    def test_get_subscriptions_empty_directory(self):
        UserToEmailDictionary.objects.all().delete()
        request = self._request()
        response = emails_view.view(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context_data["selected_sub_user"], "")
        self.assertTrue(all(
            not item["is_subscribed"]
            for item in response.context_data["subscriptions_list"]
        ))

    def test_delete_missing_record_reports_error(self):
        request = self._request("post", {"action": "delete", "pk": 999999})
        response = emails_view.view(request)
        self.assertEqual(response.status_code, 302)
        self.assertIn("Запись не найдена.", self._messages(request))

    def test_send_test_email_invalid_form_and_exception(self):
        request = self._request("post", {"action": "send_test_email", "to": ""})
        response = emails_view.view(request)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context_data["email_form"].errors)

        with patch.object(
            emails_view, "send_test_email",
            side_effect=OSError("smtp down"),
        ):
            request = self._request("post", {
                "action": "send_test_email",
                "to": "a@x.com",
                "subject": "S",
                "body": "B",
            })
            response = emails_view.view(request)
        self.assertEqual(response.status_code, 200)
        messages = self._messages(request)
        self.assertTrue(any("Не удалось отправить письмо" in m for m in messages))

    def test_send_test_email_success_redirects(self):
        with patch.object(emails_view, "send_test_email") as send:
            request = self._request("post", {
                "action": "send_test_email",
                "to": "a@x.com, b@y.com",
                "subject": "Тема",
                "body": "Текст",
            })
            response = emails_view.view(request)
        self.assertEqual(response.status_code, 302)
        send.assert_called_once_with(to="a@x.com, b@y.com", subject="Тема", body="Текст")
        self.assertTrue(any("Письмо отправлено" in m for m in self._messages(request)))

    def test_save_subscriptions_requires_user(self):
        request = self._request("post", {"action": "save_subscriptions"})
        response = emails_view.view(request)
        self.assertEqual(response.status_code, 302)
        self.assertTrue(any(
            "не выбран пользователь" in m.lower() for m in self._messages(request)
        ))

    def test_save_subscriptions_creates_and_removes(self):
        EmailSubscriptions.objects.create(
            user="Иванов Иван",
            subscription_type=EmailSubscriptionTypes.TASK_ASSIGN,
        )
        request = self._request("post", {
            "action": "save_subscriptions",
            "sub_user": "Иванов Иван",
            "sub_update_report": "on",
        })
        response = emails_view.view(request)
        self.assertEqual(response.status_code, 302)
        self.assertIn("sub_user=", response.url)
        self.assertTrue(EmailSubscriptions.objects.filter(
            user="Иванов Иван",
            subscription_type=EmailSubscriptionTypes.UPDATE_REPORT,
        ).exists())
        self.assertFalse(EmailSubscriptions.objects.filter(
            user="Иванов Иван",
            subscription_type=EmailSubscriptionTypes.TASK_ASSIGN,
        ).exists())

    def test_add_record_invalid_and_integrity_error(self):
        request = self._request("post", {"user": "", "email": "bad"})
        response = emails_view.view(request)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context_data["form"].errors)
        self.assertFalse(UserToEmailDictionary.objects.exists())

        with patch.object(
            emails_view.UserToEmailForm, "save",
            side_effect=IntegrityError("duplicate"),
        ):
            request = self._request("post", {
                "user": "Иванов Иван", "email": "ivanov@example.com",
            })
            response = emails_view.view(request)
        self.assertEqual(response.status_code, 200)
        form = response.context_data["form"]
        self.assertIn("user", form.errors)
        self.assertIn("уже есть", form.errors["user"][0])

    def test_send_test_email_splits_comma_separated_recipients(self):
        with patch.object(emails_view, "send_email_message_dl") as send:
            emails_view.send_test_email(
                to="a@x.com, b@y.com,c@z.com", subject="S", body="B",
            )
        send.assert_called_once_with(
            ["a@x.com", "b@y.com", "c@z.com"], "S", "B",
        )
        
    def test_send_mass_email_forbidden_for_non_superuser(self):
        staff_user = get_user_model().objects.create_user(
            username="regular_staff", password="x", is_staff=True, is_superuser=False,
        )
        UserToEmailDictionary.objects.create(user="Иванов Иван", email="ivanov@example.com")

        with patch.object(emails_view, "send_email_message_dl") as send:
            request = self._request(
                "post",
                {"action": "send_mass_email", "subject": "Важно", "body": "Текст"},
                user=staff_user,
            )
            response = emails_view.view(request)

        self.assertEqual(response.status_code, 403)
        send.assert_not_called()

    def test_send_mass_email_invalid_form_and_empty_directory(self):
        # Невалидная форма (пустые поля)
        request = self._request("post", {"action": "send_mass_email", "subject": "", "body": ""})
        response = emails_view.view(request)
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context_data["mass_email_form"].errors)

        # Валидная форма, но справочник пуст (ValueError)
        UserToEmailDictionary.objects.all().delete()
        with patch.object(emails_view, "send_email_message_dl") as send:
            request = self._request("post", {
                "action": "send_mass_email",
                "subject": "Релиз",
                "body": "Обновление",
            })
            response = emails_view.view(request)

        self.assertEqual(response.status_code, 200)
        send.assert_not_called()
        self.assertTrue(any(
            "нет ни одного email-адреса" in m.lower() for m in self._messages(request)
        ))

    def test_send_mass_email_exception_shows_error(self):
        UserToEmailDictionary.objects.create(user="Иванов Иван", email="ivanov@example.com")

        with patch.object(
            emails_view, "send_mass_email",
            side_effect=OSError("smtp error"),
        ):
            request = self._request("post", {
                "action": "send_mass_email",
                "subject": "Релиз",
                "body": "Обновление",
            })
            response = emails_view.view(request)

        self.assertEqual(response.status_code, 200)
        self.assertTrue(any(
            "ошибка при массовой рассылке" in m.lower() for m in self._messages(request)
        ))

    def test_send_mass_email_success_sends_to_unique_emails_and_redirects(self):
        UserToEmailDictionary.objects.all().delete()
        UserToEmailDictionary.objects.create(user="Иванов Иван", email="ivanov@example.com")
        UserToEmailDictionary.objects.create(user="Петров Пётр", email="petrov@example.com")
        # Дубликат почты не должен отправляться дважды
        UserToEmailDictionary.objects.create(user="Иванов И.", email="ivanov@example.com")

        with patch.object(emails_view, "send_email_message_dl") as send:
            request = self._request("post", {
                "action": "send_mass_email",
                "subject": "Общее объявление",
                "body": "Текст для всех разработчиков",
            })
            response = emails_view.view(request)

        self.assertEqual(response.status_code, 302)
        send.assert_called_once()
        recipients, subject, body = send.call_args.args
        self.assertEqual(set(recipients), {"ivanov@example.com", "petrov@example.com"})
        self.assertEqual(len(recipients), 2)
        self.assertEqual(subject, "Общее объявление")
        self.assertEqual(body, "Текст для всех разработчиков")
        self.assertTrue(any("2 получателей" in m for m in self._messages(request)))


class EmailFuncsTests(TestCase):
    def setUp(self):
        env_patcher = patch.dict(os.environ, {"DEBUG": "0"})
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        
    def test_format_date_takes_first_16_chars(self):
        self.assertEqual(email_funcs.format_date("11-09-2026 19:02:15:102"), "11-09-2026 19:02")
        self.assertEqual(email_funcs.format_date("short"), "short")

    def test_send_update_log_email_skips_hidden(self):
        log = UpdateLog.objects.create(
            commit_date=date(2026, 1, 2), description="d", author="nick", hidden=True,
        )
        with patch("ai.admin.emails.funcs.send_email_message_dl") as send:
            email_funcs.send_update_log_email(log)
        send.assert_not_called()

    def test_send_update_log_email_builds_text_and_recipients(self):
        log = UpdateLog.objects.create(
            commit_date=date(2026, 1, 2), description="Нововведение",
            details="Подробности", author="Nick",
        )
        with patch(
            "ai.services.user_directory.display_name_for_user", return_value="Иванов Иван"
        ), patch.object(
            email_funcs.AuthorAlias, "display_map", return_value={"nick": "Иванов Иван (42)"}
        ), patch.object(
            email_funcs, "canonical_author_map", return_value={"иванов иван": "nick"}
        ), patch.object(
            email_funcs, "get_email_of_user",
            side_effect=lambda value: {"Иванов Иван": "ivanov@x.com", "Петров Пётр": "petrov@x.com"}.get(value, ""),
        ), patch.object(
            email_funcs, "get_subscribed_users", return_value=["Петров Пётр"]
        ) as subscribers, patch(
            "ai.admin.emails.funcs.send_email_message_dl"
        ) as send:
            email_funcs.send_update_log_email(log)
        subscribers.assert_called_once_with(EmailSubscriptionTypes.UPDATE_REPORT)
        args, kwargs = send.call_args
        emails, title, text = args
        self.assertEqual(kwargs, {})
        self.assertEqual(emails, ["petrov@x.com"])
        self.assertEqual(title, "На dl.ai вышло обновление")
        self.assertIn("Иванов Иван (42)", text)
        self.assertIn("ivanov@x.com", text)
        self.assertIn("2026-01-02", text)
        self.assertIn("Нововведение", text)
        self.assertIn("Подробности", text)

    def test_send_update_log_email_empty_author_branch(self):
        log = UpdateLog.objects.create(
            commit_date=date(2026, 3, 4), description="d", author="",
        )
        with patch(
            "ai.services.user_directory.display_name_for_user", return_value="Отдел"
        ), patch.object(
            email_funcs.AuthorAlias, "display_map", return_value={"Отдел": "Отдел (1)"}
        ), patch.object(
            email_funcs, "canonical_author_map", return_value={}
        ), patch.object(
            email_funcs, "get_email_of_user", return_value="x@y.com"
        ), patch.object(
            email_funcs, "get_subscribed_users", return_value=["A B"]
        ), patch("ai.admin.emails.funcs.send_email_message_dl") as send:
            email_funcs.send_update_log_email(log)
        self.assertIn("Отдел (1)", send.call_args.args[2])

    def test_not_debug_only_blocks_in_debug_mode(self):
        log = UpdateLog.objects.create(
            commit_date=date(2026, 1, 2), description="d", author="nick",
        )
        with patch.dict(os.environ, {"DEBUG": "1"}), \
                patch("ai.admin.emails.funcs.send_email_message_dl") as send:
            email_funcs.send_update_log_email(log)
            email_funcs.send_tasks_notifications()
        send.assert_not_called()

    def test_send_tasks_notifications_subscribed_and_unsubscribed(self):
        dev = get_user_model().objects.create_user(username="dev1", password="x")
        task = AIDevTask.objects.create(
            title="Сделать фичу",
            description="Описание задачи",
            kind=AIDevTask.Kind.FRONT,
            priority_no=1,
            taken_by=dev,
            taken_at=datetime(2026, 1, 2, 10, 0, tzinfo=UTC),
        )
        with patch("builtins.print"), \
                patch.object(
                    email_funcs, "is_user_subscribed", return_value=True,
                ) as subscribed, \
                patch.object(
                    email_funcs, "get_email_of_user",
                    side_effect=lambda user: "dev1@x.com" if not isinstance(user, str) else user,
                ) as get_email, \
                patch(
                    "ai.admin.tasks._claimant_display", return_value="Иванов Иван (42)"
                ), \
                patch("ai.admin.emails.funcs.send_email_message_dl") as send, \
                contextlib.redirect_stdout(io.StringIO()):
            email_funcs.send_tasks_notifications()
        subscribed.assert_called_once_with(dev, EmailSubscriptionTypes.WEEKLY_TASKS_REPORT)
        self.assertIn(get_email.call_args_list[0].args, [(dev,)])
        args, _ = send.call_args
        self.assertEqual(args[0], ["dev1@x.com"])
        self.assertEqual(args[1], "Еженедельное напоминание о незакрытых заданиях")
        self.assertIn("Иванов Иван (42)", args[2])
        self.assertIn(task.title, args[2])
        self.assertIn("Описание задачи", args[2])
        self.assertIn("2026-01-02 10:00", args[2])

    def test_send_tasks_notifications_unsubscribed_skips_only_that_developer(self):
        dev1 = get_user_model().objects.create_user(username="dev_unsub", password="x")
        dev2 = get_user_model().objects.create_user(username="dev_sub", password="x")
        AIDevTask.objects.create(
            title="T1", kind=AIDevTask.Kind.FRONT, priority_no=1,
            taken_by=dev1, taken_at=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
        )
        AIDevTask.objects.create(
            title="T2", kind=AIDevTask.Kind.WISH, priority_no=1,
            taken_by=dev2, taken_at=datetime(2026, 1, 2, 9, 0, tzinfo=UTC),
        )
        with patch("builtins.print"), \
                patch.object(
                    email_funcs, "is_user_subscribed",
                    side_effect=lambda user, _type: user.pk == dev2.pk,
                ), \
                patch.object(email_funcs, "get_email_of_user", return_value="x@y.com"), \
                patch("ai.admin.tasks._claimant_display", return_value="Dev"), \
                patch("ai.admin.emails.funcs.send_email_message_dl") as send, \
                contextlib.redirect_stdout(io.StringIO()):
            email_funcs.send_tasks_notifications()
        send.assert_called_once()
        self.assertIn("T2", send.call_args.args[2])

    def test_send_tasks_notifications_swallows_send_exception(self):
        dev = get_user_model().objects.create_user(username="dev_err", password="x")
        AIDevTask.objects.create(
            title="T", kind=AIDevTask.Kind.FRONT, priority_no=1,
            taken_by=dev, taken_at=datetime(2026, 1, 1, 9, 0, tzinfo=UTC),
        )
        with patch("builtins.print"), \
                patch.object(email_funcs, "is_user_subscribed", return_value=True), \
                patch.object(email_funcs, "get_email_of_user", return_value="x@y.com"), \
                patch("ai.admin.tasks._claimant_display", return_value="Dev"), \
                patch(
                    "ai.admin.emails.funcs.send_email_message_dl",
                    side_effect=RuntimeError("smtp"),
                ), \
                contextlib.redirect_stdout(io.StringIO()):
            email_funcs.send_tasks_notifications()

    def test_send_task_assign_notification_unsubscribed(self):
        task = SimpleNamespace(title="T", kind="front", estimate="2d", description="D")
        with patch(
            "ai.integrations.email.get_email_of_user", return_value="a@x.com"
        ), patch.object(
            email_funcs, "is_user_subscribed", return_value=False
        ) as subscribed, patch(
            "ai.integrations.email.send_email_message_dl"
        ) as send:
            email_funcs.send_task_assign_notification(task, object(), object())
        subscribed.assert_called_once_with("a@x.com", EmailSubscriptionTypes.TASK_ASSIGN)
        send.assert_not_called()

    def test_send_task_assign_notification_subscribed(self):
        task = SimpleNamespace(
            title="Сделать", kind="front", estimate="до 2 дней", description="Детали",
        )
        with patch(
            "ai.integrations.email.get_email_of_user", return_value="a@x.com"
        ), patch.object(
            email_funcs, "is_user_subscribed", return_value=True
        ), patch(
            "ai.admin.tasks._claimant_display", return_value="Пётр Петров (42)"
        ), patch(
            "ai.services.user_directory.display_name_for_user", return_value="Иван Иванов"
        ), patch("ai.integrations.email.send_email_message_dl") as send:
            email_funcs.send_task_assign_notification(task, object(), object())
        args, _ = send.call_args
        self.assertEqual(args[0], ["a@x.com"])
        self.assertEqual(args[1], "Вам выдали задачу")
        self.assertIn("Пётр Петров (42)", args[2])
        self.assertIn("Иван Иванов", args[2])
        self.assertIn("Сделать [front](до 2 дней)", args[2])
        self.assertIn("Детали", args[2])


class EmailIntegrationTests(TestCase):
    def test_send_email_message_dl_delegates_to_generic_sender(self):
        with patch.object(email_integration, "send_email_message") as send:
            email_integration.send_email_message_dl(
                ["a@x.com"], "Subj", "Body",
            )
        send.assert_called_once_with(
            email_integration.DL_EMAIL,
            email_integration.DL_EMAIL_PASSWORD,
            ["a@x.com"], "Subj", "Body",
        )

    def test_send_email_message_skips_empty_and_invalid_recipients(self):
        with patch.object(email_integration.smtplib, "SMTP") as smtp:
            email_integration.send_email_message("from@x.com", "p", [], "S", "B")
            email_integration.send_email_message("from@x.com", "p", [""], "S", "B")
            email_integration.send_email_message(
                "from@x.com", "p", ["bad", "@no", "no@"], "S", "B",
            )
        smtp.assert_not_called()

    def test_send_email_message_sends_only_valid_addresses(self):
        server = MagicMock()
        with patch.object(
            email_integration.smtplib, "SMTP", return_value=server,
        ) as smtp_cls, patch.object(email_integration.logger, "warning") as warning:
            email_integration.send_email_message(
                "from@x.com", "secret", ["ok@x.com", "bad"], "Subj", "Body",
            )
        smtp_cls.assert_called_once_with(
            email_integration.SMTP_HOST, email_integration.SMTP_PORT, timeout=15,
        )
        server.__enter__.return_value.ehlo.assert_called()
        server.__enter__.return_value.starttls.assert_called_once()
        server.__enter__.return_value.login.assert_called_once_with("from@x.com", "secret")
        sendmail = server.__enter__.return_value.sendmail
        sendmail.assert_called_once()
        args = sendmail.call_args.args
        self.assertEqual(args[0], "from@x.com")
        self.assertEqual(args[1], ["ok@x.com"])
        self.assertIn("Subject: Subj", args[2])
        self.assertIn("To: ok@x.com", args[2])
        warning.assert_called_once()

    def test_send_email_message_smtp_error_is_swallowed(self):
        with patch.object(
            email_integration.smtplib, "SMTP", side_effect=OSError("down"),
        ), patch.object(email_integration.logger, "exception") as logged:
            email_integration.send_email_message(
                "from@x.com", "p", ["a@x.com"], "S", "B",
            )
        logged.assert_called_once()

    def test_nested_recipient_is_flattened_before_logging(self):
        with patch.object(email_integration.smtplib, "SMTP") as smtp_cls:
            email_integration.send_email_message(
                "from@x.com", "p", [("a@x.com",)], "S", "B",
            )
        smtp_cls.return_value.__enter__.return_value.sendmail.assert_called_once()
        args = smtp_cls.return_value.__enter__.return_value.sendmail.call_args.args
        self.assertEqual(args[1], ["a@x.com"])

    def test_get_email_of_user_string_object_and_missing(self):
        UserToEmailDictionary.objects.create(user="Иванов Иван", email="i@x.com")
        self.assertEqual(email_integration.get_email_of_user("  Иванов Иван  "), "i@x.com")
        self.assertEqual(email_integration.get_email_of_user("Нет Такого"), "")
        with patch(
            "ai.services.user_directory.display_name_for_user", return_value="Иванов Иван"
        ):
            self.assertEqual(email_integration.get_email_of_user(object()), "i@x.com")
        with patch(
            "ai.services.user_directory.display_name_for_user", return_value="   "
        ):
            self.assertEqual(email_integration.get_email_of_user(object()), "")

    def test_get_subscribed_users(self):
        self.assertEqual(email_integration.get_subscribed_users(""), [])
        EmailSubscriptions.objects.create(
            user="Яковлев Яков", subscription_type=EmailSubscriptionTypes.UPDATE_REPORT,
        )
        EmailSubscriptions.objects.create(
            user="Абрамов Абрам", subscription_type=EmailSubscriptionTypes.UPDATE_REPORT,
        )
        EmailSubscriptions.objects.create(
            user="Другой Пользователь", subscription_type=EmailSubscriptionTypes.TASK_ASSIGN,
        )
        self.assertEqual(
            email_integration.get_subscribed_users(EmailSubscriptionTypes.UPDATE_REPORT),
            ["Абрамов Абрам", "Яковлев Яков"],
        )

    def test_is_user_subscribed_empty_type_and_no_record(self):
        self.assertTrue(email_integration.is_user_subscribed("x", ""))
        self.assertFalse(email_integration.is_user_subscribed(
            "a@x.com", EmailSubscriptionTypes.TASK_ASSIGN,
        ))
        UserToEmailDictionary.objects.create(user="Иванов Иван", email="i@x.com")
        self.assertFalse(email_integration.is_user_subscribed(
            "  ", EmailSubscriptionTypes.TASK_ASSIGN,
        ))
        # Нет строки подписки → не подписан.
        self.assertFalse(email_integration.is_user_subscribed(
            "i@x.com", EmailSubscriptionTypes.TASK_ASSIGN,
        ))

    def test_is_user_subscribed_existing_row_means_subscribed(self):
        EmailSubscriptions.objects.create(
            user="Иванов Иван", subscription_type=EmailSubscriptionTypes.TASK_ASSIGN,
        )
        self.assertTrue(email_integration.is_user_subscribed(
            "Иванов Иван", EmailSubscriptionTypes.TASK_ASSIGN,
        ))
        # Строка другого типа не делает подписанным на этот тип.
        self.assertFalse(email_integration.is_user_subscribed(
            "Иванов Иван", EmailSubscriptionTypes.WEEKLY_TASKS_REPORT,
        ))