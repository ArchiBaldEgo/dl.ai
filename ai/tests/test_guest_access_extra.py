"""Дополнительные тесты ai/services/guest_access.py: хелперы, сессия/cookie,
создание/блокировка гостя, last_seen и cookie-атрибуты."""

import hashlib
import os
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from ai.models import GuestAccessAccount
from ai.services.guest_access import (
    GUEST_COOKIE_NAME,
    GUEST_IGNORED_DLSID_SESSION_KEY,
    GUEST_LAST_SEEN_SESSION_KEY,
    GUEST_SESSION_KEY,
    _EXTERNAL_SESSION_KEYS,
    _client_ip,
    _cookie_max_age,
    _hash_token,
    _profile_from_cookie,
    _profile_from_session,
    _unique_username,
    block_guest,
    clear_external_session_keys,
    clear_guest_session,
    create_guest,
    dlsid_is_ignored,
    forget_ignored_dlsid,
    guest_access_enabled,
    is_guest_request,
    login_guest,
    remember_ignored_dlsid,
    resolve_guest,
    set_guest_cookie,
    touch_last_seen,
    unblock_guest,
)


class _Session(dict):
    modified = False


class _RaisingSession:
    def get(self, key):
        raise RuntimeError("session backend down")


class _AuthUser:
    def __init__(self, pk):
        self.pk = pk
        self.is_authenticated = True


class GuestAccessPureHelperTests(SimpleTestCase):
    def test_guest_access_enabled_failure_and_values(self):
        with patch(
            "ai.services.guest_access.AIAppSettings.get_solo",
            side_effect=RuntimeError("no db"),
        ):
            with self.assertLogs("ai.services.guest_access", level="WARNING"):
                self.assertFalse(guest_access_enabled())

        with patch(
            "ai.services.guest_access.AIAppSettings.get_solo",
            return_value=SimpleNamespace(guest_access_enabled=True),
        ):
            self.assertTrue(guest_access_enabled())
        with patch(
            "ai.services.guest_access.AIAppSettings.get_solo",
            return_value=SimpleNamespace(),
        ):
            self.assertFalse(guest_access_enabled())

    def test_is_guest_request_branches(self):
        self.assertFalse(is_guest_request(SimpleNamespace()))
        self.assertFalse(is_guest_request(SimpleNamespace(user=None)))
        self.assertFalse(is_guest_request(
            SimpleNamespace(user=AnonymousUser(), session={GUEST_SESSION_KEY: 1}),
        ))
        self.assertFalse(is_guest_request(SimpleNamespace(user=_AuthUser(1), session=None)))
        self.assertFalse(is_guest_request(
            SimpleNamespace(user=_AuthUser(1), session=_RaisingSession()),
        ))
        self.assertFalse(is_guest_request(
            SimpleNamespace(user=_AuthUser(1), session={GUEST_SESSION_KEY: 2}),
        ))
        self.assertTrue(is_guest_request(
            SimpleNamespace(user=_AuthUser(1), session={GUEST_SESSION_KEY: 1}),
        ))

    def test_dlsid_is_ignored_branches(self):
        self.assertFalse(dlsid_is_ignored(SimpleNamespace(session=None), "abc"))
        self.assertFalse(dlsid_is_ignored(SimpleNamespace(session={}), ""))
        self.assertFalse(dlsid_is_ignored(
            SimpleNamespace(session=_RaisingSession()), "abc",
        ))
        session = {GUEST_IGNORED_DLSID_SESSION_KEY: _hash_token("abc")}
        request = SimpleNamespace(session=session)
        self.assertTrue(dlsid_is_ignored(request, "abc"))
        self.assertFalse(dlsid_is_ignored(request, "other"))

    def test_remember_and_forget_ignored_dlsid(self):
        remember_ignored_dlsid(SimpleNamespace(session=None), "abc")
        remember_ignored_dlsid(SimpleNamespace(session=_Session()), "")

        session = _Session()
        session.modified = False
        request = SimpleNamespace(session=session)
        remember_ignored_dlsid(request, "secret-dlsid")
        stored = session[GUEST_IGNORED_DLSID_SESSION_KEY]
        self.assertEqual(stored, hashlib.sha256(b"secret-dlsid").hexdigest())
        self.assertNotEqual(stored, "secret-dlsid")
        self.assertTrue(session.modified)

        # forget: session=None и отсутствующий ключ — no-op.
        forget_ignored_dlsid(SimpleNamespace(session=None))
        empty_session = _Session({"other": 1})
        empty_session.modified = False
        forget_ignored_dlsid(SimpleNamespace(session=empty_session))
        self.assertFalse(empty_session.modified)
        self.assertEqual(empty_session, {"other": 1})

        session.modified = False
        forget_ignored_dlsid(request)
        self.assertNotIn(GUEST_IGNORED_DLSID_SESSION_KEY, session)
        self.assertTrue(session.modified)

    def test_hash_token_handles_none(self):
        self.assertEqual(_hash_token(None), hashlib.sha256(b"").hexdigest())

    def test_client_ip_parsing(self):
        request = SimpleNamespace(META={
            "HTTP_X_FORWARDED_FOR": " 1.2.3.4 , 5.6.7.8",
            "REMOTE_ADDR": "9.9.9.9",
        })
        self.assertEqual(_client_ip(request), "1.2.3.4")

        request = SimpleNamespace(META={
            "HTTP_X_FORWARDED_FOR": "not-an-ip",
            "REMOTE_ADDR": "9.9.9.9",
        })
        self.assertEqual(_client_ip(request), "9.9.9.9")

        self.assertIsNone(_client_ip(SimpleNamespace(META={
            "HTTP_X_FORWARDED_FOR": "bad",
            "REMOTE_ADDR": "also-bad",
        })))
        self.assertIsNone(_client_ip(SimpleNamespace(META={})))
        self.assertEqual(
            _client_ip(SimpleNamespace(META={"REMOTE_ADDR": "::1"})),
            "::1",
        )


class GuestAccessServiceTests(TestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self._token_counter = 0

    def _new_request(self, user=None, session=None, meta=None, cookies=None):
        return SimpleNamespace(
            user=user if user is not None else AnonymousUser(),
            session=session,
            META=meta or {},
            COOKIES=cookies or {},
        )

    def _make_profile(self, *, username=None, token=None):
        self._token_counter += 1
        token = token or f"token-{self._token_counter}"
        user = self.user_model.objects.create_user(
            username=username or f"guest_extra_{self._token_counter}",
        )
        user.set_unusable_password()
        user.save(update_fields=["password"])
        profile = GuestAccessAccount.objects.create(
            user=user,
            token_hash=_hash_token(token),
            last_seen_at=timezone.now(),
            last_ip="1.1.1.1",
        )
        return profile, token

    def test_profile_from_session_branches(self):
        profile, _ = self._make_profile()
        self.assertIsNone(_profile_from_session(self._new_request()))
        self.assertIsNone(_profile_from_session(
            self._new_request(user=profile.user, session=None),
        ))
        self.assertIsNone(_profile_from_session(
            self._new_request(user=profile.user, session=_Session()),
        ))
        self.assertIsNone(_profile_from_session(
            self._new_request(user=profile.user, session=_Session({GUEST_SESSION_KEY: 999999})),
        ))
        found = _profile_from_session(self._new_request(
            user=profile.user,
            session=_Session({GUEST_SESSION_KEY: profile.user_id}),
        ))
        self.assertEqual(found.pk, profile.pk)

    def test_profile_from_cookie_and_resolve_guest(self):
        profile, token = self._make_profile(token="cookie-token")
        self.assertIsNone(_profile_from_cookie(self._new_request()))
        self.assertIsNone(_profile_from_cookie(
            self._new_request(cookies={GUEST_COOKIE_NAME: "unknown"}),
        ))
        found = _profile_from_cookie(
            self._new_request(cookies={GUEST_COOKIE_NAME: token}),
        )
        self.assertEqual(found.pk, profile.pk)

        # Нет ни сессии, ни cookie.
        self.assertEqual(resolve_guest(self._new_request()), (None, None))

        # Только cookie — возвращаем токен для продления.
        cookie_req = self._new_request(cookies={GUEST_COOKIE_NAME: token})
        self.assertEqual(resolve_guest(cookie_req), (profile, token))

        # Сессионный маркер приоритетнее: токен не возвращаем.
        session_req = self._new_request(
            user=profile.user,
            session=_Session({GUEST_SESSION_KEY: profile.user_id}),
            cookies={GUEST_COOKIE_NAME: token},
        )
        resolved, returned_token = resolve_guest(session_req)
        self.assertEqual(resolved.pk, profile.pk)
        self.assertIsNone(returned_token)

        # Чужой сессионный маркер не мешает восстановлению по cookie.
        mismatch_req = self._new_request(
            user=_AuthUser(999999),
            session=_Session({GUEST_SESSION_KEY: 999999}),
            cookies={GUEST_COOKIE_NAME: token},
        )
        resolved, returned_token = resolve_guest(mismatch_req)
        self.assertEqual(resolved.pk, profile.pk)
        self.assertEqual(returned_token, token)

    def test_unique_username_collision_and_fallback(self):
        colliding_tail = "a" * 12
        self.user_model.objects.create_user(username=f"guest_{colliding_tail}")

        with patch(
            "ai.services.guest_access.secrets.token_hex",
            side_effect=[colliding_tail, "b" * 12],
        ):
            self.assertEqual(_unique_username(), f"guest_{'b' * 12}")

        with patch(
            "ai.services.guest_access.secrets.token_hex",
            side_effect=[colliding_tail] * 10 + ["c" * 24],
        ):
            self.assertEqual(_unique_username(), f"guest_{'c' * 24}")

    def test_create_guest_success(self):
        request = self._new_request(meta={"HTTP_X_FORWARDED_FOR": "10.0.0.5"})
        with patch(
            "ai.admin.permissions.add_user_to_builtin_ai_group",
        ) as add_to_group:
            profile, token = create_guest(request)

        self.assertTrue(profile.user.username.startswith("guest_"))
        self.assertEqual(profile.user.first_name, "Гость")
        self.assertFalse(profile.user.has_usable_password())
        self.assertFalse(profile.user.is_staff)
        self.assertEqual(profile.token_hash, _hash_token(token))
        self.assertNotEqual(profile.token_hash, token)
        self.assertEqual(profile.last_ip, "10.0.0.5")
        self.assertIsNotNone(profile.last_seen_at)
        add_to_group.assert_called_once_with(profile.user)

    def test_create_guest_group_failure_is_logged(self):
        request = self._new_request(meta={"REMOTE_ADDR": "10.0.0.6"})
        with patch(
            "ai.admin.permissions.add_user_to_builtin_ai_group",
            side_effect=RuntimeError("group broken"),
        ):
            with self.assertLogs("ai.services.guest_access", level="ERROR"):
                profile, token = create_guest(request)

        self.assertTrue(token)
        self.assertEqual(profile.token_hash, _hash_token(token))
        self.assertEqual(profile.last_ip, "10.0.0.6")

    def test_clear_external_session_keys(self):
        clear_external_session_keys(None)

        untouched = _Session({"other": "keep"})
        untouched.modified = False
        clear_external_session_keys(untouched)
        self.assertFalse(untouched.modified)
        self.assertEqual(untouched, {"other": "keep"})

        session = _Session({key: "stale" for key in _EXTERNAL_SESSION_KEYS})
        session["other"] = "keep"
        session.modified = False
        clear_external_session_keys(session)
        for key in _EXTERNAL_SESSION_KEYS:
            self.assertNotIn(key, session)
        self.assertEqual(session["other"], "keep")
        self.assertTrue(session.modified)

    def test_clear_guest_session(self):
        clear_guest_session(SimpleNamespace(session=None))

        untouched = _Session({"other": 1})
        untouched.modified = False
        clear_guest_session(SimpleNamespace(session=untouched))
        self.assertFalse(untouched.modified)
        self.assertEqual(untouched, {"other": 1})

        session = _Session({
            GUEST_SESSION_KEY: 5,
            GUEST_LAST_SEEN_SESSION_KEY: 123.0,
            "other": 1,
        })
        session.modified = False
        clear_guest_session(SimpleNamespace(session=session))
        self.assertNotIn(GUEST_SESSION_KEY, session)
        self.assertNotIn(GUEST_LAST_SEEN_SESSION_KEY, session)
        self.assertEqual(session["other"], 1)
        self.assertTrue(session.modified)

    def test_login_guest_new_user(self):
        profile, _ = self._make_profile()
        session = _Session()
        request = SimpleNamespace(user=AnonymousUser(), session=session)
        with patch("ai.services.guest_access.login") as mocked_login, \
                patch("ai.services.guest_access.csrf.rotate_token") as rotate:
            login_guest(request, profile)
        mocked_login.assert_called_once_with(
            request, profile.user, backend="django.contrib.auth.backends.ModelBackend",
        )
        rotate.assert_called_once_with(request)
        self.assertEqual(session[GUEST_SESSION_KEY], profile.user_id)
        self.assertTrue(session.modified)
        self.assertIs(request._ai_provisioned_user, profile.user)

    def test_login_guest_already_same_user_skips_login_and_session_write(self):
        profile, _ = self._make_profile()
        session = _Session({GUEST_SESSION_KEY: profile.user_id})
        session.modified = False
        request = SimpleNamespace(user=profile.user, session=session)
        with patch("ai.services.guest_access.login") as mocked_login, \
                patch("ai.services.guest_access.csrf.rotate_token") as rotate:
            login_guest(request, profile)
        mocked_login.assert_not_called()
        rotate.assert_not_called()
        self.assertFalse(session.modified)
        self.assertIs(request._ai_provisioned_user, profile.user)

    def test_login_guest_different_user_and_no_session(self):
        profile, _ = self._make_profile()
        other = self.user_model.objects.create_user(username="other_guest_user")
        session = _Session({"external_session_id": "stale"})
        request = SimpleNamespace(user=other, session=session)
        with patch("ai.services.guest_access.login") as mocked_login, \
                patch("ai.services.guest_access.csrf.rotate_token") as rotate:
            login_guest(request, profile)
        mocked_login.assert_called_once()
        rotate.assert_called_once_with(request)
        self.assertNotIn("external_session_id", session)
        self.assertEqual(session[GUEST_SESSION_KEY], profile.user_id)

        # session=None, но пользователь уже тот же — ошибки быть не должно.
        no_session_req = SimpleNamespace(user=profile.user, session=None)
        with patch("ai.services.guest_access.login") as mocked_login, \
                patch("ai.services.guest_access.csrf.rotate_token") as rotate:
            login_guest(no_session_req, profile)
        mocked_login.assert_not_called()
        rotate.assert_not_called()
        self.assertIs(no_session_req._ai_provisioned_user, profile.user)

    def test_touch_last_seen_updates_and_throttles(self):
        profile, _ = self._make_profile()
        old_seen = profile.last_seen_at
        session = _Session()
        request = SimpleNamespace(
            session=session, META={"REMOTE_ADDR": "2.2.2.2"},
        )

        with patch("ai.services.guest_access.time.time", return_value=10_000.0):
            touch_last_seen(profile, request)
        profile.refresh_from_db()
        self.assertEqual(profile.last_ip, "2.2.2.2")
        self.assertGreaterEqual(profile.last_seen_at, old_seen)
        self.assertEqual(session[GUEST_LAST_SEEN_SESSION_KEY], 10_000.0)
        self.assertTrue(session.modified)

        # В пределах 300 секунд — не обновляем.
        session.modified = False
        request.META["REMOTE_ADDR"] = "3.3.3.3"
        with patch("ai.services.guest_access.time.time", return_value=10_200.0):
            touch_last_seen(profile, request)
        profile.refresh_from_db()
        self.assertEqual(profile.last_ip, "2.2.2.2")
        self.assertEqual(session[GUEST_LAST_SEEN_SESSION_KEY], 10_000.0)
        self.assertFalse(session.modified)

        # После троттлинга — снова обновляем.
        with patch("ai.services.guest_access.time.time", return_value=10_300.0):
            touch_last_seen(profile, request)
        profile.refresh_from_db()
        self.assertEqual(profile.last_ip, "3.3.3.3")
        self.assertEqual(session[GUEST_LAST_SEEN_SESSION_KEY], 10_300.0)

    def test_touch_last_seen_invalid_session_value_and_no_session(self):
        profile, _ = self._make_profile()
        session = _Session({GUEST_LAST_SEEN_SESSION_KEY: "not-a-number"})
        request = SimpleNamespace(session=session, META={"REMOTE_ADDR": "5.5.5.5"})
        with patch("ai.services.guest_access.time.time", return_value=20_000.0):
            touch_last_seen(profile, request)
        profile.refresh_from_db()
        self.assertEqual(profile.last_ip, "5.5.5.5")
        self.assertEqual(session[GUEST_LAST_SEEN_SESSION_KEY], 20_000.0)

        profile2, _ = self._make_profile()
        no_session = SimpleNamespace(session=None, META={"REMOTE_ADDR": "6.6.6.6"})
        with patch("ai.services.guest_access.time.time", return_value=30_000.0):
            touch_last_seen(profile2, no_session)
        profile2.refresh_from_db()
        self.assertEqual(profile2.last_ip, "6.6.6.6")

    def test_touch_last_seen_db_error_is_logged_and_session_untouched(self):
        profile, _ = self._make_profile()
        session = _Session()
        request = SimpleNamespace(session=session, META={"REMOTE_ADDR": "7.7.7.7"})
        with patch(
            "ai.services.guest_access.GuestAccessAccount.objects.filter",
            side_effect=RuntimeError("db down"),
        ):
            with patch("ai.services.guest_access.time.time", return_value=40_000.0):
                with self.assertLogs("ai.services.guest_access", level="WARNING"):
                    touch_last_seen(profile, request)
        self.assertNotIn(GUEST_LAST_SEEN_SESSION_KEY, session)
        self.assertFalse(session.modified)

    def test_cookie_max_age_and_set_guest_cookie(self):
        with patch.dict(os.environ, {"AI_GUEST_COOKIE_MAX_AGE": "1234"}):
            self.assertEqual(_cookie_max_age(), 1234)
        with patch.dict(os.environ, {"AI_GUEST_COOKIE_MAX_AGE": "bad"}):
            self.assertEqual(_cookie_max_age(), 60 * 60 * 24 * 30)
        with patch("ai.services.guest_access.os.getenv", return_value=None):
            self.assertEqual(_cookie_max_age(), 60 * 60 * 24 * 30)

        response = HttpResponse()
        with patch.dict(os.environ, {"AI_GUEST_COOKIE_MAX_AGE": "3600"}), \
                override_settings(
                    SESSION_COOKIE_PATH="/ai/",
                    SESSION_COOKIE_DOMAIN="example.com",
                    SESSION_COOKIE_SAMESITE="Strict",
                    SESSION_COOKIE_SECURE=True,
                ):
            set_guest_cookie(response, "guest-token")
        cookie = response.cookies[GUEST_COOKIE_NAME]
        self.assertEqual(cookie.value, "guest-token")
        self.assertEqual(cookie["max-age"], 3600)
        self.assertEqual(cookie["path"], "/ai/")
        self.assertEqual(cookie["domain"], "example.com")
        self.assertEqual(cookie["samesite"], "Strict")
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])

        fallback_response = HttpResponse()
        with patch.dict(os.environ, {"AI_GUEST_COOKIE_MAX_AGE": "bad"}), \
                override_settings(
                    SESSION_COOKIE_PATH="",
                    SESSION_COOKIE_DOMAIN=None,
                    SESSION_COOKIE_SAMESITE="",
                    SESSION_COOKIE_SECURE=False,
                ):
            set_guest_cookie(fallback_response, "guest-token")
        fallback = fallback_response.cookies[GUEST_COOKIE_NAME]
        self.assertEqual(fallback["max-age"], 60 * 60 * 24 * 30)
        self.assertEqual(fallback["path"], "/ai/")
        self.assertEqual(fallback["samesite"], "Lax")
        self.assertFalse(fallback["secure"])

    def test_block_and_unblock_guest(self):
        profile, _ = self._make_profile()
        self.assertIsNone(profile.blocked_at)

        block_guest(profile)
        profile.refresh_from_db()
        profile.user.refresh_from_db()
        self.assertIsNotNone(profile.blocked_at)
        self.assertFalse(profile.user.is_active)
        self.assertIsNotNone(profile.blocked_at)
        self.assertFalse(profile.user.is_active)

        unblock_guest(profile)
        profile.refresh_from_db()
        profile.user.refresh_from_db()
        self.assertIsNone(profile.blocked_at)
        self.assertTrue(profile.user.is_active)
        self.assertIsNone(profile.blocked_at)
        self.assertTrue(profile.user.is_active)
