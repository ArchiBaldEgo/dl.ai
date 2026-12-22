"""Дополнительные тесты ai/admin/tasks.py."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone as dt_timezone
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.db import IntegrityError
from django.db.models.query import QuerySet
from django.test import RequestFactory, TestCase
from django.utils import timezone

from ai.admin.tasks import (
    _can_edit_task,
    _claimant_display,
    _msk_day_start,
    _parse_date_param,
    admin_direction_save_view,
    admin_direction_toggle_view,
    admin_directions_view,
    admin_task_assign_view,
    admin_task_claim_view,
    admin_task_close_view,
    admin_task_create_view,
    admin_task_edit_view,
    admin_task_reopen_view,
    admin_task_reorder_view,
    admin_task_user_search_view,
    admin_tasks_view,
)
from ai.models import (
    AIAccessGroup,
    AIAdminGroupPermission,
    AIDevTask,
    DevTaskDirection,
    ExternalDLAccount,
)
from ai.tests.helpers import make_developer, make_prompt_developer
from ai.core.constants import BUILTIN_GROUP_DEVELOPER

from .helpers import _AdminViewRequestMixin


class AdminTasksExtraTests(_AdminViewRequestMixin, TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.superuser = get_user_model().objects.create_superuser(
            username="tasks_extra_super", password="x", email="t@example.com",
        )
        self.dev = get_user_model().objects.create_user(
            username="tasks_extra_dev", password="x",
        )
        make_developer(self.dev)
        self.pd = get_user_model().objects.create_user(
            username="tasks_extra_pd", password="x",
        )
        make_prompt_developer(self.pd)
        self.outsider = get_user_model().objects.create_user(
            username="tasks_extra_outsider", password="x",
        )

    def _call(self, user, view=None, method="get", path="/ai/admin/tasks/",
              data=None):
        request = self._admin_request(
            user, method=method, path=path, data=data,
        )
        return request

    def _json_request(self, user, path, body=None):
        raw = body if isinstance(body, str) else json.dumps(body or {})
        request = self._admin_request(
            user, method="post", path=path, data=raw,
            content_type="application/json",
        )
        return request

    def _messages(self, request):
        return [str(m) for m in request._messages]

    def _key_user(self, key, username):
        user = get_user_model().objects.create_user(username=username, password="x")
        perm, _ = AIAdminGroupPermission.objects.get_or_create(
            key=key, defaults={"label": key, "section": key.split(".")[0]},
        )
        group, _ = AIAccessGroup.objects.get_or_create(name=f"grp_{username}")
        group.permissions.add(perm)
        group.users.add(user)
        return user

    # --- вспомогательные функции -------------------------------------------

    def test_helpers_parse_date_msk_and_claimant_none(self):
        self.assertIsNone(_parse_date_param(None))
        self.assertIsNone(_parse_date_param(""))
        self.assertIsNone(_parse_date_param("   "))
        self.assertIsNone(_parse_date_param("not-a-date"))
        self.assertIsNone(_parse_date_param("2026-13-40"))
        self.assertEqual(_parse_date_param(" 2026-10-05 "), date(2026, 10, 5))

        start = _msk_day_start(date(2026, 10, 5))
        self.assertEqual(start.utcoffset(), timedelta(hours=3))
        # 00:00 MSK = 21:00 UTC предыдущего дня.
        self.assertEqual(
            start.astimezone(dt_timezone.utc),
            datetime(2026, 10, 4, 21, 0, tzinfo=dt_timezone.utc),
        )
        self.assertEqual(_claimant_display(None), "")

        self.assertFalse(_can_edit_task(self._call(AnonymousUser(), admin_tasks_view), None))
        task = AIDevTask.objects.create(
            title="Хотелка", kind="wish", created_by=self.dev,
        )
        request = self._call(self.dev)
        self.assertTrue(_can_edit_task(request, task))
        self.assertFalse(_can_edit_task(request, None))
        other_request = self._call(self.outsider)
        self.assertFalse(_can_edit_task(other_request, task))

    # --- страница: фильтр направлений и backfill ---------------------------

    def test_page_direction_filter_active_inactive_and_unknown(self):
        active_dir = DevTaskDirection.objects.create(
            code="extra_filter_dir", label="Фильтр-направление", sort_order=100,
        )
        inactive_dir = DevTaskDirection.objects.create(
            code="extra_inactive_dir", label="Скрытое направление",
            is_active=False, sort_order=101,
        )
        first = AIDevTask.objects.create(
            title="Первый", kind="front", priority_no=1,
            direction=active_dir.code, created_by=self.superuser,
        )
        second = AIDevTask.objects.create(
            title="Второй", kind="front", priority_no=2,
            direction=inactive_dir.code, created_by=self.superuser,
        )
        third = AIDevTask.objects.create(
            title="Третий", kind="front", priority_no=3,
            direction="", created_by=self.superuser,
        )

        resp = admin_tasks_view(self._call(
            self.superuser, admin_tasks_view,
            path=f"/ai/admin/tasks/?direction={active_dir.code}",
        ))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.context_data["current_direction"], active_dir.code)
        rows = resp.context_data["rows"]
        self.assertEqual([r["id"] for r in rows], [first.pk])
        self.assertEqual(rows[0]["direction_label"], "Фильтр-направление")
        self.assertIn(
            (active_dir.code, active_dir.label),
            resp.context_data["directions"],
        )

        # Неактивное направление сбрасывает фильтр.
        resp = admin_tasks_view(self._call(
            self.superuser, admin_tasks_view,
            path=f"/ai/admin/tasks/?direction={inactive_dir.code}",
        ))
        self.assertEqual(resp.context_data["current_direction"], "")
        self.assertEqual(
            {r["id"] for r in resp.context_data["rows"]},
            {first.pk, second.pk, third.pk},
        )

        # Неизвестное направление тоже сбрасывает фильтр.
        resp = admin_tasks_view(self._call(
            self.superuser, admin_tasks_view,
            path="/ai/admin/tasks/?direction=no_such_dir",
        ))
        self.assertEqual(resp.context_data["current_direction"], "")
        self.assertEqual(
            {r["id"] for r in resp.context_data["rows"]},
            {first.pk, second.pk, third.pk},
        )

    def test_page_swallows_education_backfill_scheduling_errors(self):
        dev = get_user_model().objects.create_user(
            username="tasks_extra_backfill", password="x",
        )
        ExternalDLAccount.objects.create(
            user=dev, external_user_id="8888", external_login="bf",
        )
        AIDevTask.objects.create(
            title="Таск бэкфилла", kind="front", priority_no=1,
            created_by=self.superuser, taken_by=dev,
        )
        with patch(
            "ai.admin.tasks.schedule_education_backfill",
            side_effect=RuntimeError("DL недоступен"),
        ), self.assertLogs("ai.admin.tasks", level="ERROR") as logged:
            resp = admin_tasks_view(self._call(self.superuser))
        self.assertEqual(resp.status_code, 200)
        self.assertIn("education backfill scheduling failed", " ".join(logged.output))

    # --- создание -----------------------------------------------------------

    def test_create_auth_direction_validation_and_integrity_error(self):
        # Аноним → 403.
        resp = admin_task_create_view(self._call(
            AnonymousUser(), admin_task_create_view, method="post",
            path="/x/tasks/create/", data={"title": "Аноним"},
        ))
        self.assertEqual(resp.status_code, 403)

        # Неизвестное направление → 400.
        resp = admin_task_create_view(self._call(
            self.superuser, admin_task_create_view, method="post",
            path="/x/tasks/create/",
            data={"title": "Таск", "direction": "no_such"},
        ))
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            json.loads(resp.content)["message"], "Неизвестное направление работы",
        )

        # Активное направление сохраняется в таске.
        direction = DevTaskDirection.objects.create(
            code="extra_create_dir", label="Создание", sort_order=102,
        )
        resp = admin_task_create_view(self._call(
            self.superuser, admin_task_create_view, method="post",
            path="/x/tasks/create/",
            data={"title": "  Новый с направлением  ", "direction": direction.code},
        ))
        self.assertEqual(resp.status_code, 200)
        task = AIDevTask.objects.get(pk=json.loads(resp.content)["id"])
        self.assertEqual(task.title, "Новый с направлением")
        self.assertEqual(task.direction, direction.code)

        # Гонка создания (IntegrityError) → 409.
        with patch.object(
            AIDevTask.objects, "create", side_effect=IntegrityError("race"),
        ):
            resp = admin_task_create_view(self._call(
                self.superuser, admin_task_create_view, method="post",
                path="/x/tasks/create/", data={"title": "Гонка"},
            ))
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(
            json.loads(resp.content)["message"],
            "Доска менялась — повторите создание",
        )

    # --- правка -------------------------------------------------------------

    def test_edit_auth_body_validation_direction_and_truncation(self):
        task = AIDevTask.objects.create(
            title="Исходный", kind="front", priority_no=1,
            created_by=self.dev,
        )
        # Аноним → 403.
        resp = admin_task_edit_view(
            self._json_request(AnonymousUser(), f"/x/{task.pk}/edit/", {}),
            task.pk,
        )
        self.assertEqual(resp.status_code, 403)

        # Пустое тело → 400 (нет названия).
        request = self._admin_request(
            self.dev, method="post", path=f"/x/{task.pk}/edit/", data=b"",
            content_type="application/json",
        )
        resp = admin_task_edit_view(request, task.pk)
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(json.loads(resp.content)["message"], "Название таска обязательно")

        # Неизвестное направление → 400, таск не изменён.
        resp = admin_task_edit_view(
            self._json_request(
                self.dev, f"/x/{task.pk}/edit/",
                {"title": "Новое", "direction": "bad_dir"},
            ),
            task.pk,
        )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(
            json.loads(resp.content)["message"], "Неизвестное направление работы",
        )
        task.refresh_from_db()
        self.assertEqual(task.title, "Исходный")

        # Валидное направление, обрезка title/estimate, strip description.
        direction = DevTaskDirection.objects.create(
            code="extra_edit_dir", label="Правка", sort_order=103,
        )
        long_title = "T" * 250
        long_estimate = "E" * 150
        resp = admin_task_edit_view(
            self._json_request(
                self.dev, f"/x/{task.pk}/edit/",
                {
                    "title": f"  {long_title}  ",
                    "description": "  Описание  ",
                    "estimate": f" {long_estimate} ",
                    "direction": direction.code,
                },
            ),
            task.pk,
        )
        self.assertEqual(resp.status_code, 200)
        data = json.loads(resp.content)
        self.assertTrue(data["ok"])
        task.refresh_from_db()
        self.assertEqual(task.title, "T" * 200)
        self.assertEqual(task.description, "Описание")
        self.assertEqual(task.estimate, "E" * 100)
        self.assertEqual(task.direction, direction.code)
        self.assertEqual(data["title"], task.title)
        self.assertEqual(data["estimate"], task.estimate)

        # Закрытый таск — 409 (даже автору).
        AIDevTask.objects.filter(pk=task.pk).update(closed_at=timezone.now())
        resp = admin_task_edit_view(
            self._json_request(
                self.dev, f"/x/{task.pk}/edit/", {"title": "После закрытия"},
            ),
            task.pk,
        )
        self.assertEqual(resp.status_code, 409)

    # --- взятие -------------------------------------------------------------

    def test_claim_auth_closed_and_unknown(self):
        task = AIDevTask.objects.create(
            title="Свободный", kind="front", priority_no=1,
        )
        # Outsider без доступа → 403 JSON.
        resp = admin_task_claim_view(
            self._call(
                self.outsider, admin_task_claim_view, method="post",
                path=f"/x/{task.pk}/claim/",
            ),
            task.pk,
        )
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(json.loads(resp.content)["ok"], False)

        # Закрытый → 409.
        closed = AIDevTask.objects.create(
            title="Закрытый", kind="front",
            closed_at=timezone.now(),
        )
        resp = admin_task_claim_view(
            self._call(
                self.dev, admin_task_claim_view, method="post",
                path=f"/x/{closed.pk}/claim/",
            ),
            closed.pk,
        )
        self.assertEqual(resp.status_code, 409)
        self.assertIn("закрыт", json.loads(resp.content)["message"])

        # Неизвестный id → 404.
        resp = admin_task_claim_view(
            self._call(
                self.dev, admin_task_claim_view, method="post",
                path="/x/999999/claim/",
            ),
            999999,
        )
        self.assertEqual(resp.status_code, 404)

    # --- перенумерация ------------------------------------------------------

    def test_reorder_auth_invalid_ids_duplicates_and_integrity_error(self):
        first = AIDevTask.objects.create(title="А", priority_no=1)
        second = AIDevTask.objects.create(title="Б", priority_no=2)

        # Аноним → 403.
        resp = admin_task_reorder_view(
            self._json_request(AnonymousUser(), "/x/tasks/reorder/", {"ids": []}),
        )
        self.assertEqual(resp.status_code, 403)

        # Не JSON → 400.
        resp = admin_task_reorder_view(
            self._json_request(self.superuser, "/x/tasks/reorder/", "not json"),
        )
        self.assertEqual(resp.status_code, 400)

        # ids не список / список не int → 400.
        for bad_ids in ("1", [first.pk, "x"], [first.pk, None], {first.pk: 1}):
            with self.subTest(ids=bad_ids):
                resp = admin_task_reorder_view(
                    self._json_request(
                        self.superuser, "/x/tasks/reorder/",
                        {"ids": bad_ids},
                    ),
                )
                self.assertEqual(resp.status_code, 400)
                self.assertEqual(
                    json.loads(resp.content)["message"], "Некорректный порядок",
                )

        # Дубликаты id → 409.
        resp = admin_task_reorder_view(
            self._json_request(
                self.superuser, "/x/tasks/reorder/",
                {"ids": [first.pk, first.pk]},
            ),
        )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(
            json.loads(resp.content)["message"],
            "Доска изменилась — обновите страницу",
        )

        # IntegrityError в транзакции → 409 и порядок не изменён.
        original_update = QuerySet.update

        def raising_update(qs, **kwargs):
            if "priority_no" in kwargs:
                raise IntegrityError("race")
            return original_update(qs, **kwargs)

        with patch.object(QuerySet, "update", raising_update):
            resp = admin_task_reorder_view(
                self._json_request(
                    self.superuser, "/x/tasks/reorder/",
                    {"ids": [second.pk, first.pk]},
                ),
            )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(
            json.loads(resp.content)["message"],
            "Доска изменилась — обновите страницу",
        )
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual(first.priority_no, 1)
        self.assertEqual(second.priority_no, 2)

    # --- поиск исполнителя --------------------------------------------------

    def test_user_search_anonymous_no_members_group_and_mapping(self):
        resp = admin_task_user_search_view(self._call(
            AnonymousUser(), admin_task_user_search_view, path="/x/users/search/",
        ))
        self.assertEqual(resp.status_code, 403)

        # Встроенная группа «Разработчик» без участников: values_list даёт
        # NULL — ветка discard(None) не должна ломать выдачу.
        AIAccessGroup.objects.filter(name=BUILTIN_GROUP_DEVELOPER).delete()
        AIAccessGroup.objects.create(name=BUILTIN_GROUP_DEVELOPER)
        users = [
            {"id": self.dev.pk, "display": self.dev.username, "dl_id": "101"},
            {"id": self.outsider.pk, "display": self.outsider.username, "dl_id": None},
        ]
        with patch(
            "ai.admin.tasks.search_users_for_sharing", return_value=users,
        ) as search:
            resp = admin_task_user_search_view(self._call(
                self.superuser, admin_task_user_search_view,
                path="/x/users/search/?q=Иван",
            ))
        self.assertEqual(resp.status_code, 200)
        search.assert_called_once_with("Иван")
        payload = json.loads(resp.content)
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["users"], [
            {
                "id": self.dev.pk, "name": self.dev.username,
                "dl_id": "101", "is_developer": False,
            },
            {
                "id": self.outsider.pk, "name": self.outsider.username,
                "dl_id": None, "is_developer": False,
            },
        ])

    # --- назначение ---------------------------------------------------------

    def test_assign_auth_invalid_json_unknown_user_race_and_notification(self):
        task = AIDevTask.objects.create(
            title="Поручить", kind="front", priority_no=1,
            created_by=self.superuser,
        )
        # Аноним → 403.
        resp = admin_task_assign_view(
            self._json_request(AnonymousUser(), f"/x/{task.pk}/assign/",
                               {"user_id": self.dev.pk}),
            task.pk,
        )
        self.assertEqual(resp.status_code, 403)

        # Не JSON → 400.
        resp = admin_task_assign_view(
            self._json_request(self.superuser, f"/x/{task.pk}/assign/", "bad"),
            task.pk,
        )
        self.assertEqual(resp.status_code, 400)

        # Неизвестный/неактивный пользователь → 404.
        inactive = get_user_model().objects.create_user(
            username="tasks_extra_inactive", password="x", is_active=False,
        )
        for user_id in (999999, inactive.pk):
            resp = admin_task_assign_view(
                self._json_request(
                    self.superuser, f"/x/{task.pk}/assign/",
                    {"user_id": user_id},
                ),
                task.pk,
            )
            self.assertEqual(resp.status_code, 404)
            self.assertEqual(
                json.loads(resp.content)["message"], "Пользователь не найден",
            )

        # Успех: уведомление отправляется, возвращается claimant/added_to_group.
        with patch(
            "ai.admin.emails.funcs.send_task_assign_notification",
        ) as notify, patch(
            "ai.admin.tasks.ensure_task_developer", return_value=True,
        ) as ensure:
            resp = admin_task_assign_view(
                self._json_request(
                    self.superuser, f"/x/{task.pk}/assign/",
                    {"user_id": self.dev.pk},
                ),
                task.pk,
            )
        self.assertEqual(resp.status_code, 200)
        payload = json.loads(resp.content)
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["added_to_group"])
        self.assertIn("tasks_extra_dev", payload["claimant"])
        ensure.assert_called_once_with(self.dev, granted_by=self.superuser)
        notify.assert_called_once()
        self.assertEqual(notify.call_args.args[1], self.dev)
        self.assertEqual(notify.call_args.args[2], self.superuser)
        task.refresh_from_db()
        self.assertEqual(task.taken_by, self.dev)

        # Гонка: UPDATE вернул 0 → 409, роль и уведомление не трогаются.
        original_update = QuerySet.update

        def fake_update(qs, **kwargs):
            if "taken_by" in kwargs and "taken_at" in kwargs:
                return 0
            return original_update(qs, **kwargs)

        with patch.object(QuerySet, "update", fake_update), patch(
            "ai.admin.tasks.ensure_task_developer",
        ) as ensure_race, patch(
            "ai.admin.emails.funcs.send_task_assign_notification",
        ) as notify_race:
            resp = admin_task_assign_view(
                self._json_request(
                    self.superuser, f"/x/{task.pk}/assign/",
                    {"user_id": self.outsider.pk},
                ),
                task.pk,
            )
        self.assertEqual(resp.status_code, 409)
        ensure_race.assert_not_called()
        notify_race.assert_not_called()

    # --- закрытие/возврат ---------------------------------------------------

    def test_close_auth_key_holder_race_and_release_exception(self):
        task = AIDevTask.objects.create(
            title="Закрыть", kind="front", priority_no=1,
            taken_by=self.dev, created_by=self.superuser,
        )
        # Аноним → 403.
        resp = admin_task_close_view(
            self._call(
                AnonymousUser(), admin_task_close_view, method="post",
                path=f"/x/{task.pk}/close/",
            ),
            task.pk,
        )
        self.assertEqual(resp.status_code, 403)

        # Ключ action.task_close закрывает чужой/любой таск.
        key_user = self._key_user("action.task_close", "tasks_extra_closer")
        with patch("ai.admin.tasks.release_task_developer_if_idle"):
            resp = admin_task_close_view(
                self._call(
                    key_user, admin_task_close_view, method="post",
                    path=f"/x/{task.pk}/close/",
                ),
                task.pk,
            )
        self.assertEqual(resp.status_code, 200)
        task.refresh_from_db()
        self.assertEqual(task.closed_by, key_user)
        self.assertIsNone(task.priority_no)

        # Сбой снятия авто-роли не ломает успешное закрытие.
        another = AIDevTask.objects.create(
            title="Закрыть 2", kind="front", priority_no=1,
            taken_by=self.dev, created_by=self.superuser,
        )
        with patch(
            "ai.admin.tasks.release_task_developer_if_idle",
            side_effect=RuntimeError("boom"),
        ), self.assertLogs("ai.admin.tasks", level="ERROR") as logged:
            resp = admin_task_close_view(
                self._call(
                    self.superuser, admin_task_close_view, method="post",
                    path=f"/x/{another.pk}/close/",
                ),
                another.pk,
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("auto-developer release failed", " ".join(logged.output))

        # Гонка: UPDATE вернул 0, но таск существует → 409 «уже закрыт».
        racing = AIDevTask.objects.create(
            title="Гонка", kind="front", priority_no=1,
        )
        original_update = QuerySet.update

        def fake_close_update(qs, **kwargs):
            if kwargs.get("closed_by") is not None:
                return 0
            return original_update(qs, **kwargs)

        with patch.object(QuerySet, "update", fake_close_update):
            resp = admin_task_close_view(
                self._call(
                    self.superuser, admin_task_close_view, method="post",
                    path=f"/x/{racing.pk}/close/",
                ),
                racing.pk,
            )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(json.loads(resp.content)["message"], "Таск уже закрыт")

        # Удалённый между чтением и UPDATE таск → 404 в ветке гонки.
        with patch.object(
            AIDevTask.objects, "filter",
        ) as filter_mock:
            # Первый filter (чтение .only().first()) отдаёт реальный объект,
            # второй (update) даёт 0, третий (exists) — False.
            from unittest.mock import MagicMock

            real_first = MagicMock()
            real_first.only.return_value.first.return_value = racing
            no_update = MagicMock()
            no_update.update.return_value = 0
            missing = MagicMock()
            missing.exists.return_value = False
            filter_mock.side_effect = [real_first, no_update, missing]
            resp = admin_task_close_view(
                self._call(
                    self.superuser, admin_task_close_view, method="post",
                    path=f"/x/{racing.pk}/close/",
                ),
                racing.pk,
            )
        self.assertEqual(resp.status_code, 404)

    def test_reopen_key_holder_race_exception_and_integrity_error(self):
        task = AIDevTask.objects.create(
            title="Вернуть", kind="front", priority_no=1,
            taken_by=self.dev, created_by=self.superuser,
            closed_at=timezone.now(), closed_by=self.superuser,
        )
        # Аноним → 403.
        resp = admin_task_reopen_view(
            self._call(
                AnonymousUser(), admin_task_reopen_view, method="post",
                path=f"/x/{task.pk}/reopen/",
            ),
            task.pk,
        )
        self.assertEqual(resp.status_code, 403)

        # Ключ action.task_close возвращает таск.
        key_user = self._key_user("action.task_close", "tasks_extra_reopener")
        with patch("ai.admin.tasks.ensure_task_developer") as ensure:
            resp = admin_task_reopen_view(
                self._call(
                    key_user, admin_task_reopen_view, method="post",
                    path=f"/x/{task.pk}/reopen/",
                ),
                task.pk,
            )
        self.assertEqual(resp.status_code, 200)
        ensure.assert_called_once_with(self.dev)
        task.refresh_from_db()
        self.assertIsNone(task.closed_at)
        self.assertEqual(task.taken_by, self.dev)

        # Сбой возврата авто-роли не ломает reopen.
        closed = AIDevTask.objects.create(
            title="Вернуть 2", kind="front", priority_no=None,
            taken_by=self.dev, closed_at=timezone.now(),
        )
        with patch(
            "ai.admin.tasks.ensure_task_developer",
            side_effect=RuntimeError("boom"),
        ), self.assertLogs("ai.admin.tasks", level="ERROR") as logged:
            resp = admin_task_reopen_view(
                self._call(
                    self.superuser, admin_task_reopen_view, method="post",
                    path=f"/x/{closed.pk}/reopen/",
                ),
                closed.pk,
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIn("auto-developer grant failed", " ".join(logged.output))

        # Гонка: UPDATE вернул 0 → 409.
        racing = AIDevTask.objects.create(
            title="Гонка reopen", kind="front", priority_no=None,
            closed_at=timezone.now(),
        )
        original_update = QuerySet.update

        def fake_reopen_update(qs, **kwargs):
            if "closed_at" in kwargs and kwargs["closed_at"] is None:
                return 0
            return original_update(qs, **kwargs)

        with patch.object(QuerySet, "update", fake_reopen_update):
            resp = admin_task_reopen_view(
                self._call(
                    self.superuser, admin_task_reopen_view, method="post",
                    path=f"/x/{racing.pk}/reopen/",
                ),
                racing.pk,
            )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(json.loads(resp.content)["message"], "Таск уже закрыт")

        # IntegrityError (гонка за max+1) → 409.
        racing2 = AIDevTask.objects.create(
            title="Гонка reopen 2", kind="front", priority_no=None,
            closed_at=timezone.now(),
        )

        def raising_reopen_update(qs, **kwargs):
            if "closed_at" in kwargs and kwargs["closed_at"] is None:
                raise IntegrityError("race")
            return original_update(qs, **kwargs)

        with patch.object(QuerySet, "update", raising_reopen_update):
            resp = admin_task_reopen_view(
                self._call(
                    self.superuser, admin_task_reopen_view, method="post",
                    path=f"/x/{racing2.pk}/reopen/",
                ),
                racing2.pk,
            )
        self.assertEqual(resp.status_code, 409)
        self.assertEqual(
            json.loads(resp.content)["message"],
            "Доска изменилась — обновите страницу",
        )
        racing2.refresh_from_db()
        self.assertIsNotNone(racing2.closed_at)

    # --- направления работы ------------------------------------------------

    def test_directions_view_access_and_context(self):
        resp = admin_directions_view(self._call(
            AnonymousUser(), admin_directions_view, path="/ai/admin/directions/",
        ))
        self.assertEqual(resp.status_code, 403)
        resp = admin_directions_view(self._call(
            self.dev, admin_directions_view, path="/ai/admin/directions/",
        ))
        self.assertEqual(resp.status_code, 403)

        active = DevTaskDirection.objects.create(
            code="extra_dir_active", label="Активное", sort_order=200,
        )
        hidden = DevTaskDirection.objects.create(
            code="extra_dir_hidden", label="Скрытое", is_active=False,
            sort_order=201,
        )
        resp = admin_directions_view(self._call(self.superuser))
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.template_name, "admin/ai/directions.html")
        self.assertEqual(list(resp.context_data["active_directions"]), list(
            DevTaskDirection.objects.filter(is_active=True).order_by("label")
        ))
        self.assertIn(hidden, list(resp.context_data["hidden_directions"]))
        self.assertIn(active, list(resp.context_data["active_directions"]))
        resp.render()
        self.assertIn("Направления работы", resp.content.decode())

    def test_directions_save_update_create_and_validation(self):
        # Не суперюзер → 403.
        resp = admin_direction_save_view(self._call(
            self.dev, admin_direction_save_view, method="post",
            path="/ai/admin/directions/save/", data={"label": "X"},
        ))
        self.assertEqual(resp.status_code, 403)

        # Пустая метка → error + redirect.
        request = self._call(
            self.superuser, admin_direction_save_view, method="post",
            path="/ai/admin/directions/save/", data={"label": "  "},
        )
        resp = admin_direction_save_view(request)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(resp.url.endswith("/ai/admin/directions/"))
        self.assertIn("Название обязательно", self._messages(request))

        # Обновление существующего по id.
        direction = DevTaskDirection.objects.create(
            code="extra_dir_edit", label="Старое", sort_order=202,
        )
        request = self._call(
            self.superuser, admin_direction_save_view, method="post",
            path="/ai/admin/directions/save/",
            data={"id": direction.pk, "label": "  Новое название  "},
        )
        resp = admin_direction_save_view(request)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("Сохранено", self._messages(request))
        direction.refresh_from_db()
        self.assertEqual(direction.label, "Новое название")

        # Создание с автоматическим кодом из кириллицы → fallback "dir".
        last = DevTaskDirection.objects.order_by("-sort_order").first()
        expected_sort = (last.sort_order + 1) if last else 1
        request = self._call(
            self.superuser, admin_direction_save_view, method="post",
            path="/ai/admin/directions/save/",
            data={"label": "Новое направление"},
        )
        resp = admin_direction_save_view(request)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("Добавлено", self._messages(request))
        created = DevTaskDirection.objects.get(code="dir")
        self.assertEqual(created.label, "Новое направление")
        self.assertEqual(created.sort_order, expected_sort)

        # Создание с явным кодом: lower/strip.
        request = self._call(
            self.superuser, admin_direction_save_view, method="post",
            path="/ai/admin/directions/save/",
            data={"label": "Явный код", "code": "  My_Code-1  "},
        )
        resp = admin_direction_save_view(request)
        self.assertEqual(resp.status_code, 302)
        self.assertTrue(DevTaskDirection.objects.filter(code="my_code-1").exists())

        # Некорректный код → error + redirect.
        request = self._call(
            self.superuser, admin_direction_save_view, method="post",
            path="/ai/admin/directions/save/",
            data={"label": "Плохой", "code": "плохой"},
        )
        resp = admin_direction_save_view(request)
        self.assertEqual(resp.status_code, 302)
        self.assertIn(
            "Код: только латиница, цифры, _ и -", self._messages(request),
        )
        self.assertFalse(DevTaskDirection.objects.filter(label="Плохой").exists())

        # Дубликат кода → error + redirect.
        request = self._call(
            self.superuser, admin_direction_save_view, method="post",
            path="/ai/admin/directions/save/",
            data={"label": "Дубль", "code": "dir"},
        )
        resp = admin_direction_save_view(request)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("Такой код уже есть", self._messages(request))

    def test_direction_toggle_access_missing_and_toggle(self):
        resp = admin_direction_toggle_view(self._call(
            self.dev, admin_direction_toggle_view, method="post",
            path="/ai/admin/directions/toggle/", data={"id": 1},
        ))
        self.assertEqual(resp.status_code, 403)

        # Не найдено → error + redirect.
        request = self._call(
            self.superuser, admin_direction_toggle_view, method="post",
            path="/ai/admin/directions/toggle/", data={"id": 999999},
        )
        resp = admin_direction_toggle_view(request)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("Направление не найдено", self._messages(request))

        direction = DevTaskDirection.objects.create(
            code="extra_dir_toggle", label="Переключатель", sort_order=203,
        )
        request = self._call(
            self.superuser, admin_direction_toggle_view, method="post",
            path="/ai/admin/directions/toggle/", data={"id": direction.pk},
        )
        resp = admin_direction_toggle_view(request)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("Направление скрыто", self._messages(request))
        direction.refresh_from_db()
        self.assertFalse(direction.is_active)

        request = self._call(
            self.superuser, admin_direction_toggle_view, method="post",
            path="/ai/admin/directions/toggle/", data={"id": direction.pk},
        )
        resp = admin_direction_toggle_view(request)
        self.assertEqual(resp.status_code, 302)
        self.assertIn("Направление показано", self._messages(request))
        direction.refresh_from_db()
        self.assertTrue(direction.is_active)
