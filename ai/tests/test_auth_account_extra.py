"""Дополнительные тесты ai/auth/account.py.

Покрывают извлечение логина/имени/учебных данных, обогащение через
get-id-user-info, создание и обновление пользователя/external-аккаунта,
коллизии username, ошибки интеграций и enrollment в базовую группу.
"""

from unittest.mock import MagicMock, patch

from django.contrib.auth import get_user_model
from django.db import IntegrityError
from django.test import TestCase

from ai.auth.account import (
    _STUDENT_INFO_FIELDS,
    _extract_external_login,
    _extract_first_last_name,
    _extract_student_info,
    _find_available_username,
    get_or_create_user_from_external,
)
from ai.models import ExternalDLAccount


class ExtractHelpersTests(TestCase):
    def test_extract_external_login_priority_and_fallbacks(self):
        self.assertEqual(
            _extract_external_login({
                "login": "  main ",
                "username": "second",
                "userName": "third",
                "nickname": "fourth",
                "nick": "fifth",
            }),
            "main",
        )
        self.assertEqual(_extract_external_login({"login": "  ", "username": " u "}), "u")
        self.assertEqual(_extract_external_login({"userName": "un"}), "un")
        self.assertEqual(_extract_external_login({"nickname": "nick"}), "nick")
        self.assertEqual(_extract_external_login({"nick": "n"}), "n")
        self.assertEqual(_extract_external_login({}), "")
        self.assertEqual(_extract_external_login({"login": None, "username": "  "}), "")

    def test_extract_first_last_name_direct_keys_and_whitespace(self):
        self.assertEqual(
            _extract_first_last_name({"firstName": " Иван ", "lastName": " Иванов "}),
            ("Иван", "Иванов"),
        )
        self.assertEqual(
            _extract_first_last_name({"first_name": "A", "familyName": "B"}),
            ("A", "B"),
        )
        # Пустое значение первого ключа — переходим к следующему.
        self.assertEqual(
            _extract_first_last_name({"firstName": "  ", "givenName": "Real"}),
            ("Real", ""),
        )
        self.assertEqual(_extract_first_last_name({}), ("", ""))

    def test_extract_first_last_name_from_name_field(self):
        self.assertEqual(
            _extract_first_last_name({"name": "Петров Пётр"}),
            ("Пётр", "Петров"),
        )
        self.assertEqual(_extract_first_last_name({"name": "Иван"}), ("Иван", ""))
        # Если одно из полей уже задано, name не разбирается.
        self.assertEqual(
            _extract_first_last_name({"name": "Петров Пётр", "firstName": "Другой"}),
            ("Другой", ""),
        )

    def test_extract_first_last_name_from_full_name_variants(self):
        self.assertEqual(
            _extract_first_last_name({"fullName": "Сидоров Иван Петрович"}),
            ("Иван", "Сидоров"),
        )
        self.assertEqual(_extract_first_last_name({"fullName": "Сидоров"}), ("Сидоров", ""))
        # fullName дополняет только отсутствующие поля.
        self.assertEqual(
            _extract_first_last_name({"firstName": "Иван", "fullName": "Сидоров Пётр"}),
            ("Иван", "Сидоров"),
        )
        self.assertEqual(
            _extract_first_last_name({"lastName": "Сидоров", "fullName": "Одинокое"}),
            ("Одинокое", "Сидоров"),
        )
        self.assertEqual(
            _extract_first_last_name({"fio": "Иванов Иван"}),
            ("Иван", "Иванов"),
        )
        # Порядок ключей: full_name проверяется раньше fio.
        self.assertEqual(
            _extract_first_last_name({"fio": "Иванов Иван", "full_name": "Петров Пётр"}),
            ("Пётр", "Петров"),
        )
        self.assertEqual(
            _extract_first_last_name({"display_name": "Петров Пётр"}),
            ("Пётр", "Петров"),
        )

    def test_extract_student_info_non_dict_education_and_conversion(self):
        info = _extract_student_info({
            "email": " s@gsu.by ",
            "education": "мусор",
        })
        self.assertEqual(info["dl_email"], "s@gsu.by")
        for field in _STUDENT_INFO_FIELDS:
            if field != "dl_email":
                self.assertEqual(info[field], "")

        info = _extract_student_info({
            "education": {
                "form": 10,
                "schoolId": "  5  ",
                "schoolKind": None,
                "schoolNo": 0,
            },
        })
        self.assertEqual(info["education_form"], "10")
        self.assertEqual(info["education_school_id"], "5")
        self.assertEqual(info["education_school_kind"], "")
        # 0 — falsy, превращается в пустую строку.
        self.assertEqual(info["education_school_no"], "")
        self.assertEqual(set(info.keys()), set(_STUDENT_INFO_FIELDS))

        info = _extract_student_info({"education": ["list", "not", "dict"]})
        self.assertEqual(info["education_form"], "")


class FindAvailableUsernameTests(TestCase):
    def test_free_and_colliding_usernames(self):
        User = get_user_model()
        self.assertEqual(_find_available_username("free_name"), "free_name")

        User.objects.create_user(username="alice", password="x")
        self.assertEqual(_find_available_username("alice"), "alice_1")

        User.objects.create_user(username="alice_1", password="x")
        self.assertEqual(_find_available_username("alice"), "alice_2")


class GetOrCreateUserTests(TestCase):
    def setUp(self):
        self.User = get_user_model()
        names_patcher = patch(
            "ai.integrations.dl_api_client.fetch_user_names",
            return_value={"first_name": "", "last_name": ""},
        )
        self.fetch_names = names_patcher.start()
        self.addCleanup(names_patcher.stop)

        edu_patcher = patch(
            "ai.integrations.dl_api_client.fetch_user_education",
            return_value={},
        )
        self.fetch_education = edu_patcher.start()
        self.addCleanup(edu_patcher.stop)

    @staticmethod
    def _payload(user_id="42", login="alice", first="Иван", last="Иванов", **extra):
        payload = {
            "userId": user_id,
            "login": login,
            "firstName": first,
            "lastName": last,
        }
        payload.update(extra)
        return payload

    def test_invalid_user_id_raises_value_error(self):
        for payload in (
            {},
            {"userId": None, "firstName": "A", "lastName": "B"},
            {"userId": "None", "firstName": "A", "lastName": "B"},
            {"userId": "", "firstName": "A", "lastName": "B"},
        ):
            with self.subTest(payload=payload):
                with self.assertRaises(ValueError):
                    get_or_create_user_from_external(payload)
        self.assertEqual(self.User.objects.count(), 0)
        self.assertEqual(ExternalDLAccount.objects.count(), 0)
        self.fetch_names.assert_not_called()
        self.fetch_education.assert_not_called()

    def test_create_race_uses_existing_linked_user_and_deletes_orphan(self):
        winner = self.User.objects.create_user(username="winner", password="x")
        winner_ext = ExternalDLAccount.objects.create(
            user=winner, external_user_id="55",
        )
        # Первый get() не находит привязку, а get_or_create возвращает
        # существующую (гонка второго запроса).
        def fake_get_or_create(*args, **kwargs):
            return winner_ext, False

        missing_qs = MagicMock()
        missing_qs.get.side_effect = ExternalDLAccount.DoesNotExist
        with patch.object(
            ExternalDLAccount.objects, "select_related",
            return_value=missing_qs,
        ), patch.object(
            ExternalDLAccount.objects, "get_or_create",
            side_effect=fake_get_or_create,
        ):
            user, created = get_or_create_user_from_external({
                "userId": "55", "login": "racer",
                "firstName": "A", "lastName": "B",
            })
        self.assertIs(user, winner)
        self.assertFalse(created)
        self.assertEqual(self.User.objects.count(), 1)

    def test_new_user_created_with_login_and_student_fields(self):
        payload = self._payload(
            user_id=42,
            login="alice",
            email="student@gsu.by",
            education={
                "form": "очная",
                "schoolId": "10",
                "schoolKind": "вуз",
                "schoolNo": "1234",
                "groupMaskId": "Г-2026-1",
                "formLetter": "Б",
                "schoolName": "ГГУ",
                "formName": "1 курс",
                "groupName": "ИТП-31",
            },
        )
        user, created = get_or_create_user_from_external(payload)
        self.assertTrue(created)
        self.assertEqual(user.username, "alice")
        self.assertEqual(user.first_name, "Иван")
        self.assertEqual(user.last_name, "Иванов")
        self.assertFalse(user.has_usable_password())

        account = ExternalDLAccount.objects.get(external_user_id="42")
        self.assertEqual(account.user_id, user.pk)
        self.assertEqual(account.external_login, "alice")
        self.assertEqual(account.external_first_name, "Иван")
        self.assertEqual(account.external_last_name, "Иванов")
        self.assertEqual(account.dl_email, "student@gsu.by")
        self.assertEqual(account.education_school_name, "ГГУ")
        self.assertEqual(account.education_group_name, "ИТП-31")
        self.fetch_names.assert_not_called()
        self.fetch_education.assert_not_called()

    def test_new_user_without_login_uses_user_id_username(self):
        payload = {"userId": "777", "firstName": "A", "lastName": "B"}
        user, created = get_or_create_user_from_external(payload)
        self.assertTrue(created)
        self.assertEqual(user.username, "user_777")
        account = ExternalDLAccount.objects.get(external_user_id="777")
        self.assertEqual(account.external_login, "")

    def test_new_user_username_collision_gets_suffix(self):
        self.User.objects.create_user(username="alice", password="x")
        user, created = get_or_create_user_from_external(self._payload(user_id="501", login="alice"))
        self.assertTrue(created)
        self.assertEqual(user.username, "alice_1")

        self.User.objects.create_user(username="bob", password="x")
        self.User.objects.create_user(username="bob_1", password="x")
        user2, _ = get_or_create_user_from_external(self._payload(user_id="502", login="bob"))
        self.assertEqual(user2.username, "bob_2")

    def test_fetch_user_names_enriches_missing_names(self):
        self.fetch_names.return_value = {"first_name": "Пётр", "last_name": "Петров"}
        user, created = get_or_create_user_from_external(
            {"userId": "42", "login": "u42"}
        )
        self.assertTrue(created)
        self.fetch_names.assert_called_once_with("42")
        self.assertEqual(user.first_name, "Пётр")
        self.assertEqual(user.last_name, "Петров")
        account = ExternalDLAccount.objects.get(external_user_id="42")
        self.assertEqual(account.external_first_name, "Пётр")
        self.assertEqual(account.external_last_name, "Петров")

    def test_fetch_user_names_only_fills_missing_fields(self):
        self.fetch_names.return_value = {"first_name": "Из API", "last_name": "Фамилия"}
        user, _ = get_or_create_user_from_external(
            {"userId": "42", "login": "u42", "firstName": "Введённое"}
        )
        self.assertEqual(user.first_name, "Введённое")
        self.assertEqual(user.last_name, "Фамилия")

    def test_fetch_user_names_failure_logged_and_continues(self):
        self.fetch_names.side_effect = RuntimeError("names api down")
        with patch("ai.auth.account.logger") as logger_mock:
            user, created = get_or_create_user_from_external(
                {"userId": "42", "login": "u42"}
            )
        self.assertTrue(created)
        self.assertEqual(user.username, "u42")
        self.assertEqual(user.first_name, "")
        logger_mock.warning.assert_called_once()

    def test_fetch_user_education_enriches_missing_fields_without_overwrite(self):
        self.fetch_education.return_value = {
            "form": "заочная",
            "schoolId": "S-1",
            "schoolKind": "вуз",
            "schoolNo": "999",
            "groupMaskId": "G-1",
            "formLetter": "Б",
            "schoolName": "ГГУ",
            "formName": "1 курс",
            "groupName": "ИТП-31",
        }
        user, created = get_or_create_user_from_external(self._payload(
            user_id="42",
            email="e@gsu.by",
            education={"form": "очная", "schoolNo": "1"},
        ))
        self.assertTrue(created)
        self.fetch_education.assert_called_once_with("42")
        account = ExternalDLAccount.objects.get(external_user_id="42")
        # Уже заполненные поля не перезаписываются.
        self.assertEqual(account.education_form, "очная")
        self.assertEqual(account.education_school_no, "1")
        # Пустые — дозаполняются из get-id-user-info.
        self.assertEqual(account.education_school_id, "S-1")
        self.assertEqual(account.education_school_kind, "вуз")
        self.assertEqual(account.education_group_mask_id, "G-1")
        self.assertEqual(account.education_form_letter, "Б")
        self.assertEqual(account.education_school_name, "ГГУ")
        self.assertEqual(account.education_form_name, "1 курс")
        self.assertEqual(account.education_group_name, "ИТП-31")
        self.assertEqual(account.dl_email, "e@gsu.by")

    def test_fetch_user_education_skipped_when_school_or_group_name_present(self):
        payload = self._payload(
            education={"schoolName": "Своя школа", "groupName": ""},
        )
        get_or_create_user_from_external(payload)
        self.fetch_education.assert_not_called()
        account = ExternalDLAccount.objects.get(external_user_id="42")
        self.assertEqual(account.education_school_name, "Своя школа")

    def test_fetch_user_education_failure_logged_and_continues(self):
        self.fetch_education.side_effect = RuntimeError("education api down")
        with patch("ai.auth.account.logger") as logger_mock:
            user, created = get_or_create_user_from_external(self._payload(
                education={"form": "очная"},
            ))
        self.assertTrue(created)
        account = ExternalDLAccount.objects.get(external_user_id="42")
        self.assertEqual(account.education_form, "очная")
        self.assertEqual(account.education_school_name, "")
        logger_mock.warning.assert_called_once()

    def test_existing_account_relogin_updates_everything(self):
        user = self.User.objects.create_user(
            username="old-login", password="x", first_name="Старое", last_name="Фамилия"
        )
        account = ExternalDLAccount.objects.create(
            user=user,
            external_user_id="42",
            external_login="old-login",
            external_first_name="Старое",
            external_last_name="Фамилия",
        )
        payload = self._payload(
            user_id="42",
            login="new-login",
            first="Новое",
            last="Новая",
            email="new@gsu.by",
            education={"form": "заочная", "schoolName": "ВУЗ", "groupName": "Группа"},
        )
        result, created = get_or_create_user_from_external(payload)
        self.assertFalse(created)
        self.assertEqual(result.pk, user.pk)
        self.fetch_names.assert_not_called()
        self.fetch_education.assert_not_called()

        account.refresh_from_db()
        user.refresh_from_db()
        self.assertEqual(account.external_login, "new-login")
        self.assertEqual(account.external_first_name, "Новое")
        self.assertEqual(account.external_last_name, "Новая")
        self.assertEqual(account.dl_email, "new@gsu.by")
        self.assertEqual(account.education_form, "заочная")
        self.assertEqual(account.education_school_name, "ВУЗ")
        self.assertEqual(account.education_group_name, "Группа")
        self.assertEqual(user.username, "new-login")
        self.assertEqual(user.first_name, "Новое")
        self.assertEqual(user.last_name, "Новая")

    def test_existing_account_relogin_username_collision_suffix(self):
        self.User.objects.create_user(username="taken", password="x")
        target = self.User.objects.create_user(username="old-name", password="x")
        ExternalDLAccount.objects.create(user=target, external_user_id="42", external_login="old-name")
        result, _ = get_or_create_user_from_external(
            self._payload(user_id="42", login="taken")
        )
        self.assertEqual(result.pk, target.pk)
        target.refresh_from_db()
        self.assertEqual(target.username, "taken_1")

    def test_existing_account_relogin_same_username_keeps_it(self):
        user = self.User.objects.create_user(username="same", password="x")
        ExternalDLAccount.objects.create(user=user, external_user_id="42", external_login="same")
        result, created = get_or_create_user_from_external(
            self._payload(user_id="42", login="same")
        )
        self.assertFalse(created)
        result.refresh_from_db()
        self.assertEqual(result.username, "same")

    def test_existing_account_empty_login_and_names_keep_stored_values(self):
        user = self.User.objects.create_user(
            username="stored-user", password="x", first_name="Сохр", last_name="Имя"
        )
        account = ExternalDLAccount.objects.create(
            user=user,
            external_user_id="42",
            external_login="stored-login",
            external_first_name="Сохр",
            external_last_name="Имя",
        )
        result, created = get_or_create_user_from_external(
            {"userId": "42", "login": "", "firstName": "", "lastName": ""}
        )
        self.assertFalse(created)
        account.refresh_from_db()
        result.refresh_from_db()
        self.fetch_names.assert_called_once_with("42")
        self.assertEqual(account.external_login, "stored-login")
        self.assertEqual(account.external_first_name, "Сохр")
        self.assertEqual(account.external_last_name, "Имя")
        self.assertEqual(result.username, "stored-user")
        self.assertEqual(result.first_name, "Сохр")
        self.assertEqual(result.last_name, "Имя")

    def test_existing_account_relogin_enriches_names_from_api(self):
        user = self.User.objects.create_user(username="u42", password="x")
        account = ExternalDLAccount.objects.create(user=user, external_user_id="42")
        self.fetch_names.return_value = {"first_name": "Пётр", "last_name": "Петров"}
        result, created = get_or_create_user_from_external({"userId": "42", "login": "u42"})
        self.assertFalse(created)
        account.refresh_from_db()
        result.refresh_from_db()
        self.assertEqual(account.external_first_name, "Пётр")
        self.assertEqual(account.external_last_name, "Петров")
        self.assertEqual(result.first_name, "Пётр")
        self.assertEqual(result.last_name, "Петров")

    def test_existing_account_does_not_call_enrollment(self):
        user = self.User.objects.create_user(username="u42", password="x")
        ExternalDLAccount.objects.create(user=user, external_user_id="42")
        with patch("ai.admin.permissions.add_user_to_builtin_ai_group") as enroll_mock:
            get_or_create_user_from_external(self._payload(user_id="42"))
        enroll_mock.assert_not_called()

    def test_new_user_enrollment_failure_propagates(self):
        with patch(
            "ai.admin.permissions.add_user_to_builtin_ai_group",
            side_effect=RuntimeError("enroll failed"),
        ), patch("ai.auth.account.logger") as logger_mock:
            with self.assertRaises(RuntimeError):
                get_or_create_user_from_external(self._payload(user_id="42"))
        logger_mock.error.assert_called_once()
        self.assertTrue(self.User.objects.filter(username="alice").exists())

    def test_create_user_integrity_error_propagates(self):
        with patch(
            "ai.auth.account.User.objects.create_user",
            side_effect=IntegrityError("duplicate username"),
        ), patch("ai.auth.account.logger") as logger_mock:
            with self.assertRaises(IntegrityError):
                get_or_create_user_from_external(self._payload(user_id="42"))
        logger_mock.error.assert_called_once()

    def test_external_account_create_integrity_error_propagates(self):
        with patch(
            "ai.auth.account.ExternalDLAccount.objects.get_or_create",
            side_effect=IntegrityError("duplicate external id"),
        ), patch("ai.auth.account.logger") as logger_mock:
            with self.assertRaises(IntegrityError):
                get_or_create_user_from_external(self._payload(user_id="42"))
        logger_mock.error.assert_called_once()
        # Юзер успел создаться до сбоя привязки external-аккаунта.
        self.assertTrue(self.User.objects.filter(username="alice").exists())
