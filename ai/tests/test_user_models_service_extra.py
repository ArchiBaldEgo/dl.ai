# Дополнительные тесты непокрытых ветвей ai/services/user_models.py.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

import asyncio
import ipaddress
import os
import socket
import sys
from types import SimpleNamespace
from unittest.mock import patch

import httpx
from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from ai.models import AIUserModel, ExternalDLAccount


class UserModelValidationExtraTests(SimpleTestCase):
    def test_is_private_ip_ranges(self):
        from ai.services.user_models import _is_private_ip

        for value in (
            "127.0.0.1", "10.0.0.1", "172.16.0.1", "192.168.1.1",
            "169.254.169.254", "0.0.0.0", "224.0.0.1", "100.64.0.1",
            "::1", "fc00::1", "fe80::1",
        ):
            self.assertTrue(_is_private_ip(ipaddress.ip_address(value)), value)
        self.assertFalse(_is_private_ip(ipaddress.ip_address("93.184.216.34")))

    def test_resolved_ips_skips_bad_sockaddr_and_value(self):
        from ai.services.user_models import _resolved_ips

        infos = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ()),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("not-an-ip", 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:4860:4860::8888", 0, 0, 0)),
        ]
        with patch("ai.services.user_models.socket.getaddrinfo", return_value=infos):
            ips = _resolved_ips("example.com")
        self.assertEqual([str(ip) for ip in ips],
                         ["93.184.216.34", "2001:4860:4860::8888"])

        with patch("ai.services.user_models.socket.getaddrinfo",
                   side_effect=UnicodeError("bad")):
            self.assertEqual(_resolved_ips("пример.рф"), [])

    def test_resolved_ips_via_doh_fallback_and_bad_answers(self):
        from ai.services.user_models import DOH_ENDPOINTS, _resolved_ips_via_doh

        calls = []

        class _Resp:
            def __init__(self, status=200, payload=None, json_exc=None):
                self.status_code = status
                self._payload = payload
                self._json_exc = json_exc

            def json(self):
                if self._json_exc:
                    raise self._json_exc
                return self._payload

        responses = [
            _Resp(status=503),  # первый резолвер: A → break и переход к следующему
            _Resp(payload={"Answer": [
                {"type": 5, "data": "example.com."},
                {"type": 1, "data": "bad-ip"},
                {"type": 28, "data": "2001:4860:4860::8888"},
                {"type": 1, "data": "93.184.216.34"},
            ]}),
            _Resp(payload={"Answer": []}),  # AAAA того же резолвера
        ]

        def fake_get(url, **kwargs):
            calls.append((url, kwargs))
            return responses.pop(0)

        with patch("ai.services.user_models.httpx.get", side_effect=fake_get):
            ips = _resolved_ips_via_doh("example.com", "http://proxy:3128")
        self.assertEqual([str(ip) for ip in ips],
                         ["2001:4860:4860::8888", "93.184.216.34"])
        self.assertEqual(calls[0][0], DOH_ENDPOINTS[0])
        self.assertEqual(calls[0][1]["proxy"], "http://proxy:3128")
        self.assertFalse(calls[0][1]["trust_env"])

        with patch("ai.services.user_models.httpx.get",
                   side_effect=ValueError("bad json")):
            self.assertEqual(_resolved_ips_via_doh("example.com", ""), [])

    def test_validate_base_url_extra_edges(self):
        from ai.services.user_models import (
            ERR_BAD_HOST, ERR_BAD_PORT, ERR_BAD_URL, ERR_DNS_UNAVAILABLE,
            ERR_NOT_HTTPS, ERR_PRIVATE_HOST, validate_base_url,
        )

        self.assertEqual(validate_base_url(""), ("", ERR_BAD_URL))
        self.assertEqual(validate_base_url("https://" + "a" * 500 + ".com/v1"),
                         ("", ERR_BAD_URL))
        self.assertEqual(validate_base_url("ftp://example.com/v1"),
                         ("", ERR_NOT_HTTPS))
        self.assertEqual(validate_base_url("https:///v1"), ("", ERR_BAD_URL))
        self.assertEqual(validate_base_url("https://[::1"), ("", ERR_BAD_URL))
        self.assertEqual(validate_base_url("https://example.com:abc/v1"),
                         ("", ERR_BAD_URL))
        self.assertEqual(validate_base_url("https://example.com:8080/v1")[1], ERR_BAD_PORT)
        with patch("ai.services.user_models._resolved_ips", return_value=[]), \
                patch("ai.services.user_models._egress_proxy", return_value=""):
            self.assertEqual(validate_base_url("https://example.com:8443/v1"),
                             ("", ERR_BAD_HOST))
        with patch("ai.services.user_models._resolved_ips",
                   return_value=[ipaddress.ip_address("93.184.216.34")]):
            self.assertEqual(validate_base_url("https://example.com:8443/v1"),
                             ("https://example.com:8443/v1", ""))
            self.assertEqual(validate_base_url("https://8.8.8.8/v1"),
                             ("", ERR_PRIVATE_HOST))
        with patch("ai.services.user_models._resolved_ips", return_value=[]), \
                patch("ai.services.user_models._egress_proxy", return_value="proxy"):
            self.assertEqual(validate_base_url("https://example.com/v1"),
                             ("", ERR_DNS_UNAVAILABLE))

    def test_egress_proxy_import_failure_and_fallbacks(self):
        from ai.services.user_models import _egress_proxy

        with patch.dict(sys.modules, {"ai.model_clients.config": None}):
            self.assertEqual(_egress_proxy(), "")
        with patch("ai.model_clients.config.proxies", {"https": " https://proxy "}):
            self.assertEqual(_egress_proxy(), "https://proxy")
        with patch("ai.model_clients.config.proxies", {"http": " http://proxy "}):
            self.assertEqual(_egress_proxy(), "http://proxy")
        with patch("ai.model_clients.config.proxies", {}):
            self.assertEqual(_egress_proxy(), "")

    def test_secret_encryption_roundtrip_and_errors(self):
        from cryptography.fernet import Fernet
        from ai.services.user_models import (
            _secret_key, decrypt_secret, encrypt_secret,
        )

        key = Fernet.generate_key().decode()
        with patch.dict(os.environ, {"AI_USER_MODEL_SECRET_KEY": ""}):
            self.assertEqual(_secret_key(), b"")
            self.assertEqual(encrypt_secret(""), "")
            self.assertEqual(encrypt_secret(" secret "), "")
            self.assertEqual(decrypt_secret(""), "")
        with patch.dict(os.environ, {"AI_USER_MODEL_SECRET_KEY": f"  {key}  "}):
            self.assertEqual(_secret_key(), key.encode())
            token = encrypt_secret(" secret ")
            self.assertTrue(token)
            self.assertNotIn("secret", token)
            self.assertEqual(decrypt_secret(token), "secret")
            self.assertEqual(decrypt_secret("не-ascii"), "")
            bad = Fernet(Fernet.generate_key()).encrypt(b"x").decode()
            self.assertEqual(decrypt_secret(bad), "")
        with patch.dict(os.environ, {"AI_USER_MODEL_SECRET_KEY": ""}):
            self.assertEqual(decrypt_secret("token"), "")

    def test_default_base_url_unknown_provider(self):
        from ai.services.user_models import default_base_url

        self.assertEqual(default_base_url("openai"), "https://api.openai.com/v1")
        self.assertEqual(default_base_url("nope"), "")


class UserModelOptionsHelpersExtraTests(TestCase):
    def setUp(self):
        self.User = get_user_model()
        self.owner = self.User.objects.create_user(
            username="umx-owner", password="x", first_name="Иван", last_name="Петров",
        )
        self.other = self.User.objects.create_user(username="umx-other", password="x")
        self.grantee = self.User.objects.create_user(username="umx-grantee", password="x")
        self.model = AIUserModel.objects.create(
            user=self.owner, title="Alpha", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="gpt-4o-mini", base_url="",
        )

    def test_user_models_for_and_sharing_guards(self):
        from ai.services.user_models import (
            public_user_models_for, shared_user_models_for, user_models_for,
        )

        for guard in (None, SimpleNamespace(is_authenticated=False)):
            self.assertEqual(user_models_for(guard), [])
            self.assertEqual(shared_user_models_for(guard), [])
            self.assertEqual(public_user_models_for(guard), [])
        fake_no_meta = SimpleNamespace(is_authenticated=True)
        fake_bad_pk = SimpleNamespace(is_authenticated=True, _meta=object(), pk="1")
        self.assertEqual(user_models_for(fake_no_meta), [])
        self.assertEqual(user_models_for(fake_bad_pk), [])
        self.assertEqual(shared_user_models_for(fake_no_meta), [])
        self.assertEqual(shared_user_models_for(fake_bad_pk), [])
        self.assertEqual(public_user_models_for(fake_no_meta), [])
        self.assertEqual(public_user_models_for(fake_bad_pk), [])

        inactive = AIUserModel.objects.create(
            user=self.owner, title="Inactive", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m", is_active=False,
        )
        self.assertEqual([m.pk for m in user_models_for(self.owner)], [self.model.pk])
        self.assertNotIn(inactive.pk, [m.pk for m in user_models_for(self.owner)])

        self.model.is_public = True
        self.model.save()
        self.model.shared_with.add(self.grantee)
        self.assertEqual([m.pk for m in shared_user_models_for(self.grantee)], [self.model.pk])
        self.assertEqual(shared_user_models_for(self.owner), [])
        self.assertEqual([m.pk for m in public_user_models_for(self.grantee)], [])
        self.assertEqual([m.pk for m in public_user_models_for(self.other)], [self.model.pk])

    @override_settings(AI_PERF_CACHE_TTL=60)
    def test_user_model_options_page_guards_and_cache(self):
        from django.core.cache import cache
        from ai.services.user_models import user_model_options_page

        self.assertEqual(user_model_options_page(None),
                         {"own": [], "shared": [], "public": []})
        self.assertEqual(user_model_options_page(SimpleNamespace(is_authenticated=False)),
                         {"own": [], "shared": [], "public": []})
        self.assertEqual(
            user_model_options_page(SimpleNamespace(is_authenticated=True)),
            {"own": [], "shared": [], "public": []},
        )
        cache.clear()
        first = user_model_options_page(self.owner)
        self.assertEqual([o["key"] for o in first["own"]], [f"User_{self.model.pk}"])
        with self.assertNumQueries(0):
            second = user_model_options_page(self.owner)
        self.assertEqual(second, first)

    def test_public_status_and_state_fields(self):
        from ai.services.user_models import (
            PUBLIC_STATUS_PENDING, PUBLIC_STATUS_PRIVATE, PUBLIC_STATUS_PUBLIC,
            PUBLIC_STATUS_REJECTED, _public_state_fields, public_status_for,
        )

        def status(**attrs):
            base = {"is_public": False, "public_requested": False,
                    "public_reviewed_at": None}
            base.update(attrs)
            return public_status_for(SimpleNamespace(**base))

        self.assertEqual(status(), PUBLIC_STATUS_PRIVATE)
        self.assertEqual(status(public_requested=True), PUBLIC_STATUS_PENDING)
        self.assertEqual(status(public_reviewed_at=timezone.now()),
                         PUBLIC_STATUS_REJECTED)
        self.assertEqual(status(is_public=True), PUBLIC_STATUS_PUBLIC)

        reviewer = self.User.objects.create_superuser(
            username="umx-reviewer", password="x", email="r@example.com",
        )
        reviewer.first_name = "Проверяющий"
        reviewer.save()
        self.model.is_public = True
        self.model.public_requested = True
        self.model.public_reviewed_by = reviewer
        self.model.public_reviewed_at = timezone.now()
        self.model.save()
        fields = _public_state_fields(self.model)
        self.assertEqual(fields["public_status"], PUBLIC_STATUS_PUBLIC)
        self.assertEqual(fields["public_reviewed_by_display"], "Проверяющий")
        self.model.public_reviewed_by = None
        self.model.save()
        self.assertEqual(_public_state_fields(self.model)["public_reviewed_by_display"], "")

    def test_labels_and_format_names(self):
        from ai.services.user_models import (
            _owner_suffix_title, _user_model_label, format_model_names,
            user_model_filter_choices, user_model_labels_for_names,
        )

        self.assertEqual(_owner_suffix_title(self.model), "Alpha — Иван Петров")
        self.assertEqual(_user_model_label(self.model), "Alpha — Иван Петров (личная)")
        no_user = SimpleNamespace(title="T", user=SimpleNamespace(is_authenticated=False))
        self.assertEqual(_owner_suffix_title(no_user), "T")
        self.assertEqual(_user_model_label(no_user), "T (личная)")

        key = f"User_{self.model.pk}"
        labels = user_model_labels_for_names([
            None, "", "Web_DeepSeek", "User_abc", f" {key} ",
            "User_999999",
        ])
        self.assertEqual(labels[key], "Alpha — Иван Петров (личная)")
        self.assertEqual(labels["User_999999"], "User_999999 (удалённая личная модель)")
        self.assertEqual(user_model_labels_for_names(None), {})
        self.assertEqual(user_model_labels_for_names(["Web_X", "User_x"]), {})

        self.assertEqual(format_model_names([]), "—")
        self.assertEqual(format_model_names([None, "", "  "]), "—")
        self.assertEqual(format_model_names([key, "Web_X"]),
                         "Alpha — Иван Петров (личная), Web_X")
        self.assertEqual(format_model_names([key, "X"], labels={key: "Label"}), "Label, X")

        choices = user_model_filter_choices()
        self.assertEqual(choices[0]["key"], key)
        self.assertEqual(choices[0]["title"], "Alpha — Иван Петров (личная)")

    def test_user_model_rows_and_admin_rows_hide_secrets(self):
        from ai.services.user_models import admin_user_model_rows, user_model_rows

        account = ExternalDLAccount.objects.create(
            user=self.owner, external_user_id="777", external_login="ivanov",
        )
        self.model.shared_with.add(self.grantee)
        self.assertEqual(user_model_rows(None), [])
        self.assertEqual(user_model_rows(SimpleNamespace(is_authenticated=False)), [])
        rows = user_model_rows(self.owner)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["base_url"], "https://api.openai.com/v1")
        self.assertEqual(row["provider_label"], "OpenAI")
        self.assertFalse(row["has_key"])
        self.assertEqual(row["grants"], [{
            "id": self.grantee.pk, "display": "umx-grantee", "dl_id": "umx-grantee",
        }])

        admin_rows = admin_user_model_rows()
        admin_row = admin_rows[0]
        self.assertEqual(admin_row["owner_display"], "Иван Петров")
        self.assertEqual(admin_row["owner_dl_id"], account.external_user_id)
        self.assertEqual(admin_row["provider_label"], "OpenAI")
        for hidden in ("base_url", "api_key_encrypted", "max_tokens",
                       "supports_vision", "supports_think"):
            self.assertNotIn(hidden, admin_row)

    def test_clean_user_text_and_coerce_bool(self):
        from ai.services.user_models import _coerce_bool, clean_user_text

        self.assertEqual(clean_user_text(None, 10), "")
        self.assertEqual(clean_user_text("  A\x01B\tC\nD  ", 100), "AB\tC\nD")
        self.assertEqual(clean_user_text("abcdef", 3), "abc")
        self.assertIs(_coerce_bool(None), False)
        self.assertIs(_coerce_bool(None, default=True), True)
        self.assertIs(_coerce_bool(True), True)
        self.assertIs(_coerce_bool(False), False)
        for value in ("1", "true", "TRUE", " on ", "yes", "да"):
            self.assertIs(_coerce_bool(value), True, value)
        for value in ("0", "false", "no", "", "нет"):
            self.assertIs(_coerce_bool(value), False, value)
        self.assertIs(_coerce_bool(1), True)
        self.assertIs(_coerce_bool([]), False)

    def test_resolve_share_users_filters_and_cap(self):
        from ai.services.user_models import _resolve_share_users

        self.assertEqual(_resolve_share_users(self.owner, None), (None, ""))
        users, error = _resolve_share_users(self.owner, "not-a-list")
        self.assertIsNone(users)
        self.assertIn("Некорректный список", error)
        self.assertEqual(_resolve_share_users(self.owner, ["abc", 0, -1, None]), ([], ""))

        inactive = self.User.objects.create_user(
            username="umx-inactive", password="x", is_active=False,
        )
        users, error = _resolve_share_users(
            self.owner, [self.owner.pk, inactive.pk, self.grantee.pk, self.grantee.pk],
        )
        self.assertEqual(error, "")
        self.assertEqual([u.pk for u in users], [self.grantee.pk])

        extra = [
            self.User.objects.create_user(username=f"umx-extra-{i}", password="x")
            for i in range(3)
        ]
        with patch("ai.services.user_models.MAX_SHARED_USERS", 2):
            users, error = _resolve_share_users(
                self.owner, [extra[0].pk, extra[1].pk, extra[2].pk],
            )
        self.assertEqual(error, "")
        self.assertEqual({u.pk for u in users}, {extra[0].pk, extra[1].pk})


class UserModelCrudExtraTests(TestCase):
    def setUp(self):
        from cryptography.fernet import Fernet
        self.User = get_user_model()
        self.owner = self.User.objects.create_user(
            username="umc-owner", password="x", first_name="Владелец",
        )
        self.other = self.User.objects.create_user(username="umc-other", password="x")
        self.superuser = self.User.objects.create_superuser(
            username="umc-super", password="x", email="s@example.com",
        )
        self.fernet_key = Fernet.generate_key().decode()
        self.base_payload = {
            "title": "Модель",
            "provider": AIUserModel.PROVIDER_OPENAI,
            "model_id": "m-1",
        }

    def test_save_user_model_validation_errors(self):
        from ai.services.user_models import save_user_model

        self.assertEqual(save_user_model(None, {}), (False, "Access denied", None))
        self.assertEqual(save_user_model(SimpleNamespace(is_authenticated=False), {})[0], False)
        self.assertEqual(save_user_model(self.owner, None)[1], "Название модели обязательно")
        self.assertEqual(save_user_model(self.owner, {"title": "  "})[1],
                         "Название модели обязательно")
        self.assertEqual(
            save_user_model(self.owner, {"title": "T", "provider": "unknown"})[1],
            "Неизвестный провайдер",
        )
        self.assertEqual(
            save_user_model(self.owner, {"title": "T", "provider": "openai"})[1],
            "ID модели у провайдера обязателен",
        )
        self.assertEqual(
            save_user_model(self.owner, {
                "title": "T", "model_id": "m", "base_url": "http://example.com",
            })[1],
            "Адрес модели должен быть по https (например https://api.example.com/v1).",
        )
        self.assertEqual(
            save_user_model(self.owner, {
                **self.base_payload, "id": "abc",
            })[1],
            "Некорректный идентификатор",
        )
        foreign = AIUserModel.objects.create(
            user=self.other, title="Чужая", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="x",
        )
        self.assertEqual(
            save_user_model(self.owner, {**self.base_payload, "id": foreign.pk})[1],
            "Модель не найдена",
        )
        self.assertEqual(
            save_user_model(self.owner, {**self.base_payload, "shared_with": "bad"})[1],
            "Некорректный список получателей доступа",
        )
        self.assertFalse(AIUserModel.objects.filter(user=self.owner).exists())

    def test_save_user_model_requires_secret_key_for_api_key(self):
        from ai.services.user_models import save_user_model

        with patch.dict(os.environ, {"AI_USER_MODEL_SECRET_KEY": ""}):
            ok, message, pk = save_user_model(
                self.owner, {**self.base_payload, "api_key": "secret"},
            )
        self.assertFalse(ok)
        self.assertIsNone(pk)
        self.assertIn("AI_USER_MODEL_SECRET_KEY", message)
        self.assertFalse(AIUserModel.objects.filter(user=self.owner).exists())

    def test_save_user_model_defaults_clamping_cleaning_and_encryption(self):
        from ai.services.user_models import decrypt_secret, save_user_model

        with patch.dict(os.environ, {"AI_USER_MODEL_SECRET_KEY": self.fernet_key}):
            ok, message, pk = save_user_model(self.owner, {
                "title": "  My\x01Model  ",
                "provider": "",
                "model_id": "model-x",
                "api_key": " top-secret ",
                "max_tokens": "abc",
                "supports_vision": True,
                "is_active": False,
            })
        self.assertTrue(ok, message)
        model = AIUserModel.objects.get(pk=pk)
        self.assertEqual(model.title, "MyModel")
        self.assertEqual(model.provider, AIUserModel.PROVIDER_OPENAI)
        self.assertEqual(model.base_url, "https://api.openai.com/v1")
        self.assertEqual(model.max_tokens, 8000)
        self.assertTrue(model.supports_vision)
        self.assertFalse(model.supports_think)
        self.assertFalse(model.is_active)
        self.assertTrue(model.api_key_encrypted)
        self.assertNotIn("top-secret", model.api_key_encrypted)
        with patch.dict(os.environ, {"AI_USER_MODEL_SECRET_KEY": self.fernet_key}):
            self.assertEqual(decrypt_secret(model.api_key_encrypted), "top-secret")

        ok, _, pk_low = save_user_model(self.owner, {
            **self.base_payload, "title": "Low", "max_tokens": 10,
        })
        self.assertTrue(ok)
        self.assertEqual(AIUserModel.objects.get(pk=pk_low).max_tokens, 256)
        ok, _, pk_high = save_user_model(self.owner, {
            **self.base_payload, "title": "High", "max_tokens": 999999,
        })
        self.assertTrue(ok)
        self.assertEqual(AIUserModel.objects.get(pk=pk_high).max_tokens, 200000)

        # Обновление без api_key не стирает сохранённый ключ.
        encrypted_before = model.api_key_encrypted
        with patch.dict(os.environ, {"AI_USER_MODEL_SECRET_KEY": self.fernet_key}):
            ok, message, same_pk = save_user_model(self.owner, {
                "id": model.pk, "title": "MyModel2",
                "provider": AIUserModel.PROVIDER_OPENAI, "model_id": "model-x",
                "supports_vision": True,
            })
        self.assertTrue(ok, message)
        model.refresh_from_db()
        self.assertEqual(same_pk, model.pk)
        self.assertEqual(model.api_key_encrypted, encrypted_before)
        self.assertTrue(model.is_active)  # is_active не передан → True

    def test_save_user_model_public_request_and_legacy_flag(self):
        from ai.services.user_models import save_user_model

        ok, _, pk = save_user_model(self.owner, {**self.base_payload, "is_public": True})
        self.assertTrue(ok)
        model = AIUserModel.objects.get(pk=pk)
        self.assertFalse(model.is_public)
        self.assertTrue(model.public_requested)

        ok, _, _ = save_user_model(self.owner, {
            **self.base_payload, "id": pk, "public_request": False,
        })
        self.assertTrue(ok)
        model.refresh_from_db()
        self.assertFalse(model.public_requested)

        model.is_public = True
        model.public_requested = True
        model.public_reviewed_by = self.superuser
        model.public_reviewed_at = timezone.now()
        model.save()
        ok, _, _ = save_user_model(self.owner, {
            **self.base_payload, "id": pk, "public_request": True,
        })
        self.assertTrue(ok)
        model.refresh_from_db()
        # Уже опубликована — повторная заявка не сбрасывает публикацию.
        self.assertTrue(model.is_public)

        ok, _, _ = save_user_model(self.owner, {
            **self.base_payload, "id": pk, "public_request": False,
        })
        self.assertTrue(ok)
        model.refresh_from_db()
        self.assertFalse(model.is_public)
        self.assertFalse(model.public_requested)
        self.assertIsNone(model.public_reviewed_by)
        self.assertIsNone(model.public_reviewed_at)

    def test_save_user_model_config_change_revokes_publication(self):
        from ai.services.user_models import save_user_model

        model = AIUserModel.objects.create(
            user=self.owner, title="Публичная", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m-1", base_url="https://api.openai.com/v1",
            is_public=True, public_reviewed_by=self.superuser,
            public_reviewed_at=timezone.now(),
        )
        # Изменение title не является сменой конфигурации.
        ok, _, _ = save_user_model(self.owner, {
            "id": model.pk, "title": "Новое имя",
            "provider": AIUserModel.PROVIDER_OPENAI, "model_id": "m-1",
        })
        self.assertTrue(ok)
        model.refresh_from_db()
        self.assertTrue(model.is_public)

        # Смена model_id снимает публикацию.
        ok, _, _ = save_user_model(self.owner, {
            "id": model.pk, "title": "Новое имя",
            "provider": AIUserModel.PROVIDER_OPENAI, "model_id": "m-2",
        })
        self.assertTrue(ok)
        model.refresh_from_db()
        self.assertFalse(model.is_public)
        self.assertFalse(model.public_requested)
        self.assertIsNone(model.public_reviewed_by)
        self.assertIsNone(model.public_reviewed_at)

    def test_save_user_model_shared_with_preserved_when_omitted(self):
        from ai.services.user_models import save_user_model

        ok, _, pk = save_user_model(self.owner, {
            **self.base_payload, "shared_with": [self.other.pk],
        })
        self.assertTrue(ok)
        model = AIUserModel.objects.get(pk=pk)
        self.assertEqual(list(model.shared_with.all()), [self.other])
        ok, _, _ = save_user_model(self.owner, {
            **self.base_payload, "id": pk, "title": "No share payload",
        })
        self.assertTrue(ok)
        model.refresh_from_db()
        self.assertEqual(list(model.shared_with.all()), [self.other])
        ok, _, _ = save_user_model(self.owner, {
            **self.base_payload, "id": pk, "shared_with": [],
        })
        self.assertTrue(ok)
        self.assertEqual(list(model.shared_with.all()), [])

    def test_set_user_model_access_branches(self):
        from ai.services.user_models import set_user_model_access

        model = AIUserModel.objects.create(
            user=self.owner, title="Доступ", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m",
        )
        self.assertEqual(set_user_model_access(None, model.pk), (False, "Access denied"))
        self.assertEqual(set_user_model_access(self.owner, "abc"),
                         (False, "Некорректный идентификатор"))
        self.assertEqual(set_user_model_access(self.owner, 0),
                         (False, "Некорректный идентификатор"))
        self.assertEqual(set_user_model_access(self.owner, -5),
                         (False, "Некорректный идентификатор"))
        self.assertEqual(set_user_model_access(self.owner, 999999),
                         (False, "Модель не найдена"))
        self.assertEqual(set_user_model_access(self.other, model.pk),
                         (False, "Модель не найдена"))
        self.assertEqual(
            set_user_model_access(self.owner, model.pk, is_public=True),
            (False, "Публикацию подтверждает суперпользователь"),
        )
        self.assertEqual(
            set_user_model_access(self.superuser, model.pk, public_request=True),
            (False, "Заявку рассматривает суперпользователь"),
        )
        self.assertEqual(
            set_user_model_access(self.owner, model.pk, shared_with_ids="bad"),
            (False, "Некорректный список получателей доступа"),
        )

        # Владелец создаёт/снимает заявку.
        ok, message = set_user_model_access(self.owner, model.pk, public_request=True)
        self.assertEqual((ok, message), (True, ""))
        model.refresh_from_db()
        self.assertTrue(model.public_requested)
        ok, _ = set_user_model_access(self.owner, model.pk, public_request=False)
        self.assertTrue(ok)
        model.refresh_from_db()
        self.assertFalse(model.public_requested)

        # Суперюзер одобряет и затем отклоняет публикацию.
        ok, _ = set_user_model_access(self.superuser, model.pk, is_public=True)
        self.assertTrue(ok)
        model.refresh_from_db()
        self.assertTrue(model.is_public)
        self.assertFalse(model.public_requested)
        self.assertEqual(model.public_reviewed_by, self.superuser)
        self.assertIsNotNone(model.public_reviewed_at)

        ok, _ = set_user_model_access(self.superuser, model.pk, is_public=False)
        self.assertTrue(ok)
        model.refresh_from_db()
        self.assertFalse(model.is_public)
        self.assertEqual(model.public_reviewed_by, self.superuser)

        # Только shared_with, без смены публичности.
        ok, _ = set_user_model_access(
            self.superuser, model.pk, shared_with_ids=[self.other.pk],
        )
        self.assertTrue(ok)
        self.assertEqual(list(model.shared_with.all()), [self.other])
        # Ничего не передано — no-op, возвращает успех.
        ok, message = set_user_model_access(self.owner, model.pk)
        self.assertEqual((ok, message), (True, ""))

    def test_delete_user_model_branches(self):
        from ai.services.user_models import delete_user_model

        model = AIUserModel.objects.create(
            user=self.owner, title="Удалить", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m",
        )
        self.assertEqual(delete_user_model(None, model.pk), (False, "Access denied"))
        self.assertEqual(delete_user_model(self.owner, "abc"),
                         (False, "Некорректный идентификатор"))
        self.assertEqual(delete_user_model(self.owner, 999999),
                         (False, "Модель не найдена"))
        self.assertEqual(delete_user_model(self.other, model.pk),
                         (False, "Модель не найдена"))
        self.assertTrue(AIUserModel.objects.filter(pk=model.pk).exists())
        self.assertEqual(delete_user_model(self.owner, model.pk), (True, ""))
        self.assertFalse(AIUserModel.objects.filter(pk=model.pk).exists())

    def test_find_user_model_guards_and_inactive_owner(self):
        from ai.services.user_models import find_user_model

        model = AIUserModel.objects.create(
            user=self.owner, title="Найти", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m", is_public=True,
        )
        key = f"User_{model.pk}"
        self.assertIsNone(find_user_model(None, key))
        self.assertIsNone(find_user_model(SimpleNamespace(is_authenticated=False), key))
        self.assertIsNone(find_user_model(self.owner, "Web_DeepSeek"))
        self.assertIsNone(find_user_model(self.owner, "User_abc"))
        self.assertIsNone(find_user_model(self.owner, "User_0"))

        model.is_active = False
        model.save()
        self.assertIsNone(find_user_model(self.owner, key))
        model.is_active = True
        model.save()

        self.owner.is_active = False
        self.owner.save()
        self.assertEqual(find_user_model(self.owner, key).pk, model.pk)
        self.assertIsNone(find_user_model(self.other, key))

    def test_call_user_model_input_validation_and_images(self):
        from ai.services.user_models import call_user_model

        def make_model(**overrides):
            data = {
                "pk": 7, "provider": "openai", "model_id": "model-x",
                "base_url": "https://api.example.com/v1",
                "api_key_encrypted": "cipher", "max_tokens": None,
                "supports_vision": False,
            }
            data.update(overrides)
            return SimpleNamespace(**data)

        content, tokens, is_error, cut, prompt = asyncio.run(
            call_user_model(make_model(provider="custom", base_url=""), "hi")
        )
        self.assertTrue(is_error)
        self.assertIn("Не задан адрес", content)
        self.assertEqual(tokens, 0)
        self.assertFalse(cut)
        self.assertEqual(prompt, 0)

        content, _, is_error, _, _ = asyncio.run(call_user_model(
            make_model(supports_vision=False), "hi",
            images=[{"data": b"abc"}],
        ))
        self.assertTrue(is_error)
        self.assertIn("не умеет работать с изображениями", content)

        captured = {}
        response = _FakeResponse(payload={
            "choices": [{"message": {"content": "ok"}, "finish_reason": "length"}],
            "usage": {"completion_tokens": 3, "prompt_tokens": 5},
        })
        with patch("ai.services.user_models.decrypt_secret", return_value="secret"), \
                patch("ai.services.user_models._egress_proxy", return_value=""), \
                patch("ai.services.user_models.httpx.AsyncClient",
                      _fake_async_client(response=response, captured=captured)):
            result = asyncio.run(call_user_model(
                make_model(supports_vision=True), "привет",
                images=[
                    None,
                    {"data": None},
                    {"data": b"abc", "mime": "image/jpeg"},
                    {"data": b"xyz"},
                ],
            ))
        self.assertEqual(result, ("ok", 3, False, True, 5))
        self.assertEqual(captured["url"],
                         "https://api.example.com/v1/chat/completions")
        self.assertEqual(captured["headers"]["Authorization"], "Bearer secret")
        self.assertEqual(captured["json"]["max_tokens"], 8000)
        parts = captured["json"]["messages"][0]["content"]
        self.assertEqual(parts[0], {"type": "text", "text": "привет"})
        self.assertEqual(len(parts), 3)
        self.assertTrue(parts[1]["image_url"]["url"].startswith(
            "data:image/jpeg;base64,"))
        self.assertTrue(parts[2]["image_url"]["url"].startswith(
            "data:image/png;base64,"))

    def test_call_user_model_invalid_images_keeps_text_and_optional_auth(self):
        from ai.services.user_models import call_user_model

        model = SimpleNamespace(
            pk=8, provider="openai", model_id="m",
            base_url="https://api.example.com/v1/", api_key_encrypted="",
            max_tokens=100, supports_vision=True,
        )
        captured = {}
        response = _FakeResponse(payload={
            "choices": [{"message": {"content": "ok"}}],
        })
        with patch("ai.services.user_models.decrypt_secret", return_value=""), \
                patch("ai.services.user_models._egress_proxy", return_value=""), \
                patch("ai.services.user_models.httpx.AsyncClient",
                      _fake_async_client(response=response, captured=captured)):
            result = asyncio.run(call_user_model(
                model, "text", images=[None, {"data": b""}],
            ))
        self.assertEqual(result, ("ok", 0, False, False, 0))
        self.assertNotIn("Authorization", captured["headers"])
        self.assertEqual(captured["json"]["messages"][0]["content"], "text")
        self.assertEqual(captured["json"]["max_tokens"], 100)
        self.assertEqual(captured["url"],
                         "https://api.example.com/v1/chat/completions")

    def test_call_user_model_transport_and_response_errors(self):
        from ai.services.user_models import call_user_model

        model = SimpleNamespace(
            pk=9, provider="openai", model_id="m",
            base_url="https://api.example.com/v1", api_key_encrypted="",
            max_tokens=100, supports_vision=False,
        )

        def _call(response=None, exc=None):
            with patch("ai.services.user_models.decrypt_secret", return_value=""), \
                    patch("ai.services.user_models._egress_proxy", return_value=""), \
                    patch("ai.services.user_models.httpx.AsyncClient",
                          _fake_async_client(response=response, exc=exc)):
                return asyncio.run(call_user_model(model, "hi"))

        content, _, is_error, _, _ = _call(exc=httpx.TimeoutException("t"))
        self.assertTrue(is_error)
        self.assertIn("Таймаут", content)

        content, _, is_error, _, _ = _call(exc=RuntimeError("network"))
        self.assertTrue(is_error)
        self.assertIn("Ошибка подключения", content)
        self.assertIn("network", content)

        content, _, is_error, _, _ = _call(response=_FakeResponse(status_code=500))
        self.assertTrue(is_error)
        self.assertEqual(content, "Модель вернула ошибку 500.")

        content, _, is_error, _, _ = _call(
            response=_FakeResponse(json_exc=ValueError("bad json")))
        self.assertTrue(is_error)
        self.assertEqual(content, "Модель вернула ответ в неожиданном формате.")

        content, _, is_error, _, _ = _call(
            response=_FakeResponse(payload={"choices": []}))
        self.assertTrue(is_error)
        self.assertEqual(content, "Модель вернула пустой ответ.")

        content, _, is_error, _, _ = _call(response=_FakeResponse(payload={
            "choices": [{"message": {"content": "   "}}],
        }))
        self.assertTrue(is_error)
        self.assertEqual(content, "Модель вернула пустой ответ.")


class _FakeResponse:
    def __init__(self, status_code=200, payload=None, json_exc=None):
        self.status_code = status_code
        self._payload = payload
        self._json_exc = json_exc

    def json(self):
        if self._json_exc is not None:
            raise self._json_exc
        return self._payload


def _fake_async_client(response=None, exc=None, captured=None):
    class _FakeClient:
        def __init__(self, **kwargs):
            if captured is not None:
                captured["client_kwargs"] = kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc_info):
            return False

        async def post(self, url, **kwargs):
            if captured is not None:
                captured["url"] = url
                captured.update(kwargs)
            if exc is not None:
                raise exc
            return response

    return _FakeClient
