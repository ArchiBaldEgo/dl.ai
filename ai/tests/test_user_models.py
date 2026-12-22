# Генерируемый тестовый модуль (выделен из бывшего ai/tests.py).
# Mock-атрибуты на request — штатная Django-идиома; глушим проверки pyright.
# pyright: basic, reportAttributeAccessIssue=false, reportAssignmentIssue=false

from django.contrib.auth import get_user_model
from django.test import SimpleTestCase, RequestFactory, TestCase, TransactionTestCase
import json
from django.http import HttpResponse
from django.utils import timezone
from unittest.mock import patch
from types import SimpleNamespace
from ai.admin import PromptAdmin
from ai.models import AIRequestLog, ExternalDLAccount, Prompt
from ai.services import ModelCaller

from .helpers import (
    _AdminViewRequestMixin,
)


class UserModelSecurityTests(SimpleTestCase):
    """SSRF-защита поля «адрес модели» (владелец просил защиту от атак)."""

    def test_http_is_rejected(self):
        from ai.services.user_models import ERR_NOT_HTTPS, validate_base_url
        _, error = validate_base_url("http://api.example.com/v1")
        self.assertEqual(error, ERR_NOT_HTTPS)

    def test_localhost_is_rejected(self):
        from ai.services.user_models import ERR_PRIVATE_HOST, validate_base_url
        from unittest.mock import patch
        import socket
        # localhost резолвится в 127.0.0.1 — подменяем DNS, чтобы тест не
        # зависел от резолвера хоста.
        fake = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
        with patch("ai.services.user_models.socket.getaddrinfo", return_value=fake):
            _, error = validate_base_url("https://localhost/v1")
        self.assertEqual(error, ERR_PRIVATE_HOST)

    def test_private_ip_literal_is_rejected(self):
        from ai.services.user_models import ERR_PRIVATE_HOST, validate_base_url
        for url in ("https://127.0.0.1/v1", "https://10.0.0.5/v1",
                    "https://192.168.1.1/v1", "https://169.254.169.254/latest"):
            _, error = validate_base_url(url)
            self.assertEqual(error, ERR_PRIVATE_HOST, url)

    def test_credentials_in_url_are_rejected(self):
        from ai.services.user_models import ERR_CREDENTIALS_IN_URL, validate_base_url
        _, error = validate_base_url("https://user:pass@api.example.com/v1")
        self.assertEqual(error, ERR_CREDENTIALS_IN_URL)

    def test_non_standard_port_is_rejected(self):
        from ai.services.user_models import ERR_BAD_PORT, validate_base_url
        _, error = validate_base_url("https://api.example.com:8080/v1")
        self.assertEqual(error, ERR_BAD_PORT)

    def test_https_public_url_passes(self):
        from ai.services.user_models import validate_base_url
        from unittest.mock import patch
        import socket
        # DNS подменяем: тест проверяет ЛОГИКУ валидации, а не доступ к
        # внешней сети. Без подмены тест падал («Не удалось разрешить адрес
        # модели») на любом хосте без внешнего DNS — в т.ч. на проде.
        fake = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        with patch("ai.services.user_models.socket.getaddrinfo", return_value=fake):
            url, error = validate_base_url("https://api.openai.com/v1")
        self.assertEqual(error, "")
        self.assertEqual(url, "https://api.openai.com/v1")

    def test_dns_rebinding_to_localhost_is_rejected(self):
        # Домен резолвится в приватный адрес — такой endpoint запрещён
        # (иначе «свой» домен → 127.0.0.1 обходит фильтр по литералу).
        from ai.services.user_models import ERR_PRIVATE_HOST, validate_base_url
        from unittest.mock import patch
        import socket
        fake = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
        with patch("ai.services.user_models.socket.getaddrinfo", return_value=fake):
            _, error = validate_base_url("https://my-own-domain.example/v1")
        self.assertEqual(error, ERR_PRIVATE_HOST)

    def test_unresolvable_host_without_proxy_is_rejected(self):
        # Нет прокси и нет прямого DNS → адрес проверить нечем: отказ.
        from ai.services.user_models import ERR_BAD_HOST, validate_base_url
        from unittest.mock import patch
        import socket
        with patch(
            "ai.services.user_models.socket.getaddrinfo",
            side_effect=socket.gaierror,
        ), patch("ai.services.user_models._egress_proxy", return_value=""):
            _, error = validate_base_url("https://api.mistral.ai/v1")
        self.assertEqual(error, ERR_BAD_HOST)

    def test_unresolvable_host_is_resolved_via_doh_through_proxy(self):
        # Корпоративная сеть: прямой DNS внешние имена не разрешает, выход
        # только через прокси. SSRF-проверка должна пройти через DoH.
        from ai.services.user_models import validate_base_url
        from unittest.mock import patch
        import socket

        class _Resp:
            status_code = 200

            def json(self):
                return {"Answer": [
                    {"type": 5, "data": "api.mistral.ai."},  # CNAME — пропуск
                    {"type": 1, "data": "172.66.2.203"},
                ]}

        calls = []

        def fake_doh(url, **kwargs):
            calls.append((url, kwargs))
            # AAAA-ответов нет — тип просто не поддерживается резолвером.
            return _Resp()

        with patch(
            "ai.services.user_models.socket.getaddrinfo",
            side_effect=socket.gaierror,
        ), patch(
            "ai.services.user_models._egress_proxy",
            return_value="http://proxy.gsu.by:3128",
        ), patch("ai.services.user_models.httpx.get", side_effect=fake_doh):
            url, error = validate_base_url("https://api.mistral.ai/v1")
        self.assertEqual(error, "")
        self.assertEqual(url, "https://api.mistral.ai/v1")
        # DoH шёл через ТОТ ЖЕ прокси и по IP-литеральному эндпоинту.
        self.assertTrue(calls)
        self.assertEqual(calls[0][1]["proxy"], "http://proxy.gsu.by:3128")
        self.assertTrue(calls[0][0].startswith("https://1.1.1.1/"))

    def test_doh_unreachable_with_proxy_reports_network_error(self):
        # Прокси есть, но ни прямой DNS, ни DoH не ответили — сообщение
        # должно указывать на сеть, а не на «неверный домен».
        from ai.services.user_models import ERR_DNS_UNAVAILABLE, validate_base_url
        from unittest.mock import patch
        import socket
        with patch(
            "ai.services.user_models.socket.getaddrinfo",
            side_effect=socket.gaierror,
        ), patch(
            "ai.services.user_models._egress_proxy",
            return_value="http://proxy.gsu.by:3128",
        ), patch(
            "ai.services.user_models.httpx.get",
            side_effect=OSError("proxy unreachable"),
        ):
            _, error = validate_base_url("https://api.mistral.ai/v1")
        self.assertEqual(error, ERR_DNS_UNAVAILABLE)

    def test_doh_private_answer_is_rejected(self):
        # DoH вернул приватный адрес → SSRF-фильтр срабатывает и на этом пути.
        from ai.services.user_models import ERR_PRIVATE_HOST, validate_base_url
        from unittest.mock import patch
        import socket

        class _Resp:
            status_code = 200

            def json(self):
                return {"Answer": [{"type": 1, "data": "10.0.0.5"}]}

        with patch(
            "ai.services.user_models.socket.getaddrinfo",
            side_effect=socket.gaierror,
        ), patch(
            "ai.services.user_models._egress_proxy",
            return_value="http://proxy.gsu.by:3128",
        ), patch("ai.services.user_models.httpx.get", return_value=_Resp()):
            _, error = validate_base_url("https://internal.example/v1")
        self.assertEqual(error, ERR_PRIVATE_HOST)

    def test_default_base_urls_are_https(self):
        from ai.services.user_models import PROVIDER_BASE_URLS
        for provider, url in PROVIDER_BASE_URLS.items():
            self.assertTrue(url.startswith("https://"), provider)

class UserModelCallProxyTests(SimpleTestCase):
    """Вызов личной модели идёт тем же прокси, что и остальные провайдеры.

    В проде прямой выход в интернет закрыт — без прокси модель была бы
    недостижима, даже если адрес сохранён.
    """

    @staticmethod
    def _model():
        from types import SimpleNamespace
        return SimpleNamespace(
            pk=7,
            provider="openai",
            model_id="mistral-large-latest",
            base_url="https://api.mistral.ai/v1",
            api_key_encrypted="",
            max_tokens=8000,
        )

    @staticmethod
    def _fake_async_client(captured):
        """httpx.AsyncClient-двойник: копит kwargs и отдаёт валидный ответ."""

        class _FakeClient:
            def __init__(self, **kwargs):
                captured.update(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc_info):
                return False

            async def post(self, url, **kwargs):
                class _Resp:
                    status_code = 200

                    def json(self):
                        return {
                            "choices": [{"message": {"content": "ок"}}],
                            "usage": {"completion_tokens": 1, "prompt_tokens": 1},
                        }

                return _Resp()

        return _FakeClient

    def test_call_uses_configured_proxy(self):
        import asyncio
        from unittest.mock import patch
        from ai.services.user_models import call_user_model

        captured = {}
        with patch(
            "ai.services.user_models._egress_proxy",
            return_value="http://proxy.gsu.by:3128",
        ), patch(
            "ai.services.user_models.httpx.AsyncClient",
            self._fake_async_client(captured),
        ):
            content, _, is_error, _, _ = asyncio.run(
                call_user_model(self._model(), "привет")
            )
        self.assertFalse(is_error)
        self.assertEqual(content, "ок")
        self.assertEqual(captured["proxy"], "http://proxy.gsu.by:3128")
        # Никакого неявного чтения env-прокси: прокси задан явно.
        self.assertFalse(captured["trust_env"])

    def test_call_without_proxy_goes_direct(self):
        import asyncio
        from unittest.mock import patch
        from ai.services.user_models import call_user_model

        captured = {}
        with patch(
            "ai.services.user_models._egress_proxy", return_value="",
        ), patch(
            "ai.services.user_models.httpx.AsyncClient",
            self._fake_async_client(captured),
        ):
            asyncio.run(call_user_model(self._model(), "привет"))
        self.assertIsNone(captured["proxy"])

class UserModelIsolationTests(TestCase):
    """Личные модели видны ТОЛЬКО владельцу."""

    def setUp(self):
        from ai.models import AIUserModel
        self.user_model = get_user_model()
        self.owner = self.user_model.objects.create_user(username="um-owner", password="x")
        self.other = self.user_model.objects.create_user(username="um-other", password="x")
        self.model = AIUserModel.objects.create(
            user=self.owner,
            title="Моя модель",
            provider=AIUserModel.PROVIDER_OPENAI,
            model_id="gpt-4o-mini",
            base_url="https://api.openai.com/v1",
        )

    def test_options_only_for_owner(self):
        from ai.services.user_models import user_model_options
        self.assertEqual(len(user_model_options(self.owner)), 1)
        self.assertEqual(user_model_options(self.other), [])

    def test_find_user_model_is_owner_scoped(self):
        from ai.services.user_models import find_user_model
        key = f"User_{self.model.pk}"
        self.assertIsNotNone(find_user_model(self.owner, key))
        # Чужой пользователь ключ НЕ находит — вызов чужой модели невозможен.
        self.assertIsNone(find_user_model(self.other, key))

class UserModelCallerIsolationTests(TransactionTestCase):
    """ModelCaller не даёт вызвать ЧУЖУЮ личную модель.

    Отдельный TransactionTestCase: поиск модели идёт из другого потока
    (sync_to_async), а sqlite в TestCase держит транзакцию — таблица
    заблокирована для чужого соединения.
    """

    def test_foreign_key_is_rejected(self):
        import asyncio
        from ai.models import AIUserModel
        from ai.services.model_caller import ModelCaller
        user_model = get_user_model()
        owner = user_model.objects.create_user(username="mc-owner", password="x")
        other = user_model.objects.create_user(username="mc-other", password="x")
        model = AIUserModel.objects.create(
            user=owner, title="Моя", provider=AIUserModel.PROVIDER_OPENAI, model_id="m",
        )
        key = f"User_{model.pk}"
        result = asyncio.run(
            ModelCaller().call("привет", "client-1", key, language="ru", user=other)
        )
        self.assertTrue(result.is_error)
        self.assertIn(key, result.response_text)

class UserModelsAdminViewTests(_AdminViewRequestMixin, TestCase):
    """Страница «Мои AI-модели»: создание/удаление только своих записей."""

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.user = self.user_model.objects.create_user(username="um-admin", password="x")
        # Право на страницу «Мои AI-модели» (page.user_models) выдаём
        # группой доступа — ровно так, как это делает прод-миграция 0067.
        group = self._view_as_group("UM-группа", ["page.user_models"])
        group.users.add(self.user)
        from ai.models import AIUserModel
        self.foreign = AIUserModel.objects.create(
            user=self.user_model.objects.create_user(username="um-foreign", password="x"),
            title="Чужая",
            provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m",
        )

    def _post(self, path, payload):
        """POST на create/delete — вьюхи вызываются напрямую.

        ai.admin.urls отдаёт get_ai_admin_urls() (без module-level
        urlpatterns), поэтому маршрут резолвим по имени view-функции.
        """
        request = self._admin_request(
            self.user, method="post", path=path,
            data=json.dumps(payload), content_type="application/json",
        )
        if path.endswith("/create/"):
            from ai.admin.user_models import admin_user_model_create_view
            return admin_user_model_create_view(request)
        from ai.admin.user_models import admin_user_model_delete_view
        return admin_user_model_delete_view(request)

    def test_list_shows_only_own_models(self):
        from ai.models import AIUserModel
        mine = AIUserModel.objects.create(
            user=self.user, title="Своя", provider=AIUserModel.PROVIDER_OPENAI, model_id="m",
        )
        request = self._admin_request(self.user, path="/ai/admin/user-models/")
        from ai.admin.user_models import admin_user_models_view
        response = admin_user_models_view(request)
        ids = [row["id"] for row in response.context_data["user_models"]]
        self.assertIn(mine.pk, ids)
        self.assertNotIn(self.foreign.pk, ids)
        # Таблица «Все модели» — только реальному суперюзеру.
        self.assertIsNone(response.context_data["all_models"])

    def test_cannot_update_foreign_model(self):
        response = self._post("/ai/admin/user-models/create/", {
            "id": self.foreign.pk,
            "title": "Взлом",
            "provider": "openai",
            "model_id": "x",
        })
        self.assertEqual(response.status_code, 404)

    def test_cannot_delete_foreign_model(self):
        response = self._post("/ai/admin/user-models/delete/", {"id": self.foreign.pk})
        self.assertEqual(response.status_code, 404)
        from ai.models import AIUserModel
        self.assertTrue(AIUserModel.objects.filter(pk=self.foreign.pk).exists())

    def test_create_rejects_private_base_url(self):
        response = self._post("/ai/admin/user-models/create/", {
            "title": "Локальная",
            "provider": "custom",
            "model_id": "m",
            "base_url": "https://127.0.0.1/v1",
        })
        self.assertEqual(response.status_code, 400)

class MyModelsClientViewTests(TestCase):
    """Клиентская страница «Мои AI-модели» (/ai/my-models/).

    Обычный пользователь (не сотрудник админки) должен иметь доступ к
    своим моделям: страница клиентская (/ai/my-models/), гейт — как у
    страниц чата (_has_page_access), а не админский.
    """

    def setUp(self):
        self.factory = RequestFactory()
        self.user_model = get_user_model()
        self.user = self.user_model.objects.create_user(username="mm-user", password="x")

    def _client_request(self, user, method="get", path="/ai/my-models/", body=None):
        """Запрос клиентской страницы: тело — сырой JSON (content_type)."""
        if body is None:
            request = getattr(self.factory, method)(path)
        else:
            request = getattr(self.factory, method)(
                path, data=body, content_type="application/json",
            )
        request.user = user
        request.session = {}
        request.COOKIES = {}
        return request

    def test_page_renders_for_ordinary_user(self):
        from ai.views import my_models_view
        request = self._client_request(self.user)
        with patch("ai.views.get_external_user_id_from_request", return_value="777"):
            response = my_models_view(request)
        self.assertEqual(response.status_code, 200)

    def test_page_forbidden_without_external_id(self):
        from ai.views import my_models_view
        request = self._client_request(self.user)
        with patch("ai.views.get_external_user_id_from_request", return_value=""):
            response = my_models_view(request)
        self.assertEqual(response.status_code, 403)

    def test_save_creates_own_model(self):
        from ai.views import my_model_save_view
        request = self._client_request(
            self.user, method="post", path="/ai/my-models/create/",
            body=json.dumps({
                "title": "Моя модель",
                "provider": "openai",
                "model_id": "gpt-4o-mini",
            }),
        )
        with patch("ai.views.get_external_user_id_from_request", return_value="777"):
            response = my_model_save_view(request)
        self.assertEqual(response.status_code, 200)
        from ai.models import AIUserModel
        self.assertTrue(
            AIUserModel.objects.filter(user=self.user, model_id="gpt-4o-mini").exists()
        )

    def test_cannot_touch_foreign_model(self):
        from ai.models import AIUserModel
        from ai.views import my_model_delete_view
        foreign = AIUserModel.objects.create(
            user=self.user_model.objects.create_user(username="mm-other", password="x"),
            title="Чужая", provider=AIUserModel.PROVIDER_OPENAI, model_id="m",
        )
        request = self._client_request(
            self.user, method="post", path="/ai/my-models/delete/",
            body=json.dumps({"id": foreign.pk}),
        )
        with patch("ai.views.get_external_user_id_from_request", return_value="777"):
            response = my_model_delete_view(request)
        self.assertEqual(response.status_code, 404)
        self.assertTrue(AIUserModel.objects.filter(pk=foreign.pk).exists())

    def test_page_separates_panel_rows_from_selector_options(self):
        """Строки таблицы и опции селектора — разные списки: раньше обе
        назывались ``user_models``, из-за чего optgroup рендерился с
        пустыми value (у строк таблицы нет ``key``)."""
        from ai.models import AIUserModel
        from ai.views import my_models_view
        model = AIUserModel.objects.create(
            user=self.user, title="Своя", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m",
        )
        from django.http import HttpResponse
        request = self._client_request(self.user)
        with patch("ai.views.get_external_user_id_from_request", return_value="777"), \
                patch("ai.views.render", return_value=HttpResponse("ok")) as render_mock:
            my_models_view(request)
        context = render_mock.call_args[0][2]
        self.assertEqual([row["id"] for row in context["user_models"]], [model.pk])
        self.assertEqual(
            [opt["key"] for opt in context["user_models_options"]],
            [f"User_{model.pk}"],
        )
        self.assertIsNone(context["all_models"])

    def test_all_models_table_only_for_real_superuser(self):
        from ai.views import my_models_view
        from django.http import HttpResponse
        self.user.is_superuser = True
        self.user.save(update_fields=["is_superuser"])
        request = self._client_request(self.user)
        with patch("ai.views.get_external_user_id_from_request", return_value="777"), \
                patch("ai.views.render", return_value=HttpResponse("ok")) as render_mock:
            my_models_view(request)
        self.assertIsNotNone(render_mock.call_args[0][2]["all_models"])

        # «Посмотреть как…» — эмуляция честная: таблицы нет.
        setattr(self.user, "_ai_view_as_group_pk", 1)
        try:
            request = self._client_request(self.user)
            with patch("ai.views.get_external_user_id_from_request",
                       return_value="777"), \
                    patch("ai.views.render", return_value=HttpResponse("ok")) as render_mock:
                my_models_view(request)
        finally:
            delattr(self.user, "_ai_view_as_group_pk")
        self.assertIsNone(render_mock.call_args[0][2]["all_models"])

class UserModelSharingTests(TestCase):
    """Доступ к личным моделям: приватная / адресная выдача / публичная."""

    def setUp(self):
        from ai.models import AIUserModel
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(username="sh-owner", password="x")
        self.friend = user_model.objects.create_user(username="sh-friend", password="x")
        self.stranger = user_model.objects.create_user(username="sh-stranger", password="x")
        self.model = AIUserModel.objects.create(
            user=self.owner, title="Общая", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m", base_url="https://api.openai.com/v1",
        )
        self.key = f"User_{self.model.pk}"

    def test_private_model_stays_invisible(self):
        from ai.services.user_models import find_user_model, user_model_options
        self.assertEqual(len(user_model_options(self.owner)), 1)
        self.assertEqual(user_model_options(self.friend), [])
        self.assertIsNone(find_user_model(self.friend, self.key))

    def test_shared_model_visible_to_grantee_only(self):
        from ai.services.user_models import (
            find_user_model, shared_user_model_options,
        )
        self.model.shared_with.add(self.friend)
        options = shared_user_model_options(self.friend)
        self.assertEqual([o["key"] for o in options], [self.key])
        self.assertEqual(options[0]["access"], "shared")
        # В списке — только название; владелец отдельным полем (title-tooltip),
        # чтобы одинаковые названия различались.
        self.assertEqual(options[0]["title"], "Общая")
        self.assertIn("sh-owner", options[0]["owner"])
        self.assertIsNotNone(find_user_model(self.friend, self.key))
        self.assertIsNone(find_user_model(self.stranger, self.key))
        self.assertEqual(shared_user_model_options(self.stranger), [])

    def test_public_model_visible_to_everyone_but_owner(self):
        from ai.services.user_models import (
            find_user_model, public_user_model_options, user_model_options,
        )
        self.model.is_public = True
        self.model.save(update_fields=["is_public"])
        self.assertEqual(
            [o["key"] for o in public_user_model_options(self.stranger)],
            [self.key],
        )
        self.assertEqual(public_user_model_options(self.stranger)[0]["access"], "public")
        self.assertIsNotNone(find_user_model(self.stranger, self.key))
        # Своя модель не дублируется в «Публичных».
        self.assertEqual(public_user_model_options(self.owner), [])
        self.assertEqual(len(user_model_options(self.owner)), 1)

    def test_public_model_granted_goes_to_shared_group_only(self):
        from ai.services.user_models import (
            public_user_model_options, shared_user_model_options,
        )
        self.model.is_public = True
        self.model.save(update_fields=["is_public"])
        self.model.shared_with.add(self.friend)
        self.assertEqual(
            [o["key"] for o in shared_user_model_options(self.friend)], [self.key],
        )
        self.assertEqual(public_user_model_options(self.friend), [])

    def test_inactive_model_and_owner_are_hidden(self):
        from ai.models import AIUserModel
        from ai.services.user_models import find_user_model
        self.model.is_public = True
        self.model.save(update_fields=["is_public"])
        self.model.is_active = False
        self.model.save(update_fields=["is_active"])
        self.assertIsNone(find_user_model(self.stranger, self.key))

        self.model.is_active = True
        self.model.save(update_fields=["is_active"])
        user_model = get_user_model()
        user_model.objects.filter(pk=self.owner.pk).update(is_active=False)
        self.owner.refresh_from_db()
        self.assertIsNone(find_user_model(self.stranger, self.key))

    def test_owner_hint_distinguishes_duplicate_titles(self):
        from ai.models import AIUserModel
        from ai.services.user_models import public_user_model_options
        self.owner.first_name = "Иван"
        self.owner.save(update_fields=["first_name"])
        self.model.is_public = True
        self.model.save(update_fields=["is_public"])
        AIUserModel.objects.create(
            user=self.friend, title="Общая", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m2", is_public=True,
        )
        options = public_user_model_options(self.stranger)
        self.assertEqual(len(options), 2)
        # В видимом списке — только название; владелец отдельным полем
        # (шаблон выводит его в title-tooltip).
        self.assertEqual({option["title"] for option in options}, {"Общая"})
        owners = {option["owner"] for option in options}
        self.assertEqual(len(owners), 2)
        self.assertTrue(any("Иван" in owner for owner in owners))

class UserModelSharingCrudTests(TestCase):
    """Сохранение доступа владельцем: поля, валидация, обратная совместимость."""

    def setUp(self):
        from ai.models import AIUserModel
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(username="crud-owner", password="x")
        self.friend = user_model.objects.create_user(username="crud-friend", password="x")
        self.friend2 = user_model.objects.create_user(username="crud-friend2", password="x")
        self.inactive = user_model.objects.create_user(
            username="crud-inactive", password="x", is_active=False,
        )
        self.model = AIUserModel.objects.create(
            user=self.owner, title="Моя", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m", base_url="https://api.openai.com/v1",
        )

    def _payload(self, **overrides):
        payload = {
            "id": self.model.pk, "title": "Моя", "provider": "openai",
            "model_id": "m", "base_url": "https://api.openai.com/v1",
            "max_tokens": 8000, "is_active": True,
        }
        payload.update(overrides)
        return payload

    def test_owner_requests_public_access(self):
        from ai.services.user_models import save_user_model
        ok, message, _ = save_user_model(self.owner, self._payload(
            is_public=True,
            shared_with=[self.friend.pk, self.friend2.pk, self.friend.pk],
        ))
        self.assertTrue(ok, message)
        self.model.refresh_from_db()
        # Публичность НЕ включается сразу: создаётся заявка на модерацию.
        self.assertFalse(self.model.is_public)
        self.assertTrue(self.model.public_requested)
        self.assertIsNone(self.model.public_reviewed_at)
        self.assertEqual(
            set(self.model.shared_with.values_list("pk", flat=True)),
            {self.friend.pk, self.friend2.pk},
        )

    def test_legacy_payload_keeps_current_access(self):
        from ai.services.user_models import save_user_model
        self.model.is_public = True
        self.model.save(update_fields=["is_public"])
        self.model.shared_with.add(self.friend)
        ok, message, _ = save_user_model(self.owner, self._payload(title="Новое имя"))
        self.assertTrue(ok, message)
        self.model.refresh_from_db()
        self.assertTrue(self.model.is_public)
        self.assertEqual(
            list(self.model.shared_with.values_list("pk", flat=True)),
            [self.friend.pk],
        )

    def test_self_inactive_and_bad_ids_are_filtered(self):
        from ai.services.user_models import save_user_model
        ok, message, _ = save_user_model(self.owner, self._payload(
            shared_with=[self.owner.pk, self.inactive.pk, "мусор", -5,
                         self.friend.pk],
        ))
        self.assertTrue(ok, message)
        self.assertEqual(
            list(self.model.shared_with.values_list("pk", flat=True)),
            [self.friend.pk],
        )

    def test_share_cap(self):
        from ai.services import user_models as service
        with patch.object(service, "MAX_SHARED_USERS", 1):
            ok, message, _ = service.save_user_model(self.owner, self._payload(
                shared_with=[self.friend.pk, self.friend2.pk],
            ))
        self.assertTrue(ok, message)
        self.assertEqual(self.model.shared_with.count(), 1)

    def test_foreign_model_is_untouched(self):
        from ai.models import AIUserModel
        from ai.services.user_models import save_user_model
        user_model = get_user_model()
        foreign_owner = user_model.objects.create_user(username="crud-fo", password="x")
        foreign = AIUserModel.objects.create(
            user=foreign_owner, title="Чужая",
            provider=AIUserModel.PROVIDER_OPENAI, model_id="fm",
        )
        ok, message, _ = save_user_model(self.owner, {
            "id": foreign.pk, "title": "Взлом", "provider": "openai",
            "model_id": "x", "is_public": True, "shared_with": [self.friend.pk],
        })
        self.assertFalse(ok)
        self.assertEqual(message, "Модель не найдена")
        foreign.refresh_from_db()
        self.assertEqual(foreign.title, "Чужая")
        self.assertFalse(foreign.is_public)
        self.assertEqual(foreign.shared_with.count(), 0)

class UserModelSuperuserAccessTests(_AdminViewRequestMixin, TestCase):
    """Суперюзер меняет ТОЛЬКО доступ к чужим моделям."""

    def setUp(self):
        from ai.models import AIUserModel
        self.factory = RequestFactory()
        user_model = get_user_model()
        self.superuser = user_model.objects.create_superuser(
            username="su-access", password="x", email="su@t.com",
        )
        self.owner = user_model.objects.create_user(username="su-owner", password="x")
        self.grantee = user_model.objects.create_user(username="su-grantee", password="x")
        self.model = AIUserModel.objects.create(
            user=self.owner, title="Чужая", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="orig-model", base_url="https://api.example.com/v1",
            api_key_encrypted="cipher", max_tokens=1234,
        )

    def _post(self, user, payload):
        from ai.admin.user_models import admin_user_model_access_view
        request = self._admin_request(
            user, method="post", path="/ai/admin/user-models/access/",
            data=json.dumps(payload), content_type="application/json",
        )
        return admin_user_model_access_view(request)

    def test_superuser_changes_access_only(self):
        response = self._post(self.superuser, {
            "id": self.model.pk, "is_public": True,
            "shared_with": [self.grantee.pk],
            # Конфигурация в теле — должна игнорироваться.
            "title": "Взлом", "model_id": "hacked", "api_key": "new",
        })
        self.assertEqual(response.status_code, 200)
        self.model.refresh_from_db()
        self.assertTrue(self.model.is_public)
        self.assertEqual(
            list(self.model.shared_with.values_list("pk", flat=True)),
            [self.grantee.pk],
        )
        self.assertEqual(self.model.title, "Чужая")
        self.assertEqual(self.model.model_id, "orig-model")
        self.assertEqual(self.model.api_key_encrypted, "cipher")
        self.assertEqual(self.model.max_tokens, 1234)

    def test_partial_payload_does_not_wipe_other_setting(self):
        """POST только с is_public не снимает выданные гранты (и наоборот)."""
        self.model.shared_with.set([self.grantee])
        response = self._post(self.superuser, {
            "id": self.model.pk, "is_public": True,
        })
        self.assertEqual(response.status_code, 200)
        self.model.refresh_from_db()
        self.assertTrue(self.model.is_public)
        self.assertEqual(
            list(self.model.shared_with.values_list("pk", flat=True)),
            [self.grantee.pk],
        )
        response = self._post(self.superuser, {
            "id": self.model.pk, "shared_with": [],
        })
        self.assertEqual(response.status_code, 200)
        self.model.refresh_from_db()
        self.assertTrue(self.model.is_public)
        self.assertEqual(list(self.model.shared_with.all()), [])

    def test_non_superuser_gets_not_found(self):
        group = self._view_as_group("SU-группа", ["page.user_models"])
        group.users.add(self.grantee)
        response = self._post(self.grantee, {
            "id": self.model.pk, "is_public": True, "shared_with": [],
        })
        self.assertEqual(response.status_code, 404)
        self.model.refresh_from_db()
        self.assertFalse(self.model.is_public)

    def test_view_as_superuser_is_rejected(self):
        setattr(self.superuser, "_ai_view_as_group_pk", 1)
        try:
            response = self._post(self.superuser, {
                "id": self.model.pk, "is_public": True, "shared_with": [],
            })
        finally:
            delattr(self.superuser, "_ai_view_as_group_pk")
        self.assertEqual(response.status_code, 404)

    def test_all_models_rows_show_identity_but_not_secrets(self):
        from ai.services.user_models import admin_user_model_rows
        rows = admin_user_model_rows()
        row = next(item for item in rows if item["id"] == self.model.pk)
        self.assertEqual(row["owner_display"], "su-owner")
        # Суперюзер должен понимать, что одобряет: провайдер и ID видны.
        self.assertEqual(row["provider"], "openai")
        self.assertEqual(row["provider_label"], "OpenAI")
        self.assertEqual(row["model_id"], "orig-model")
        # Endpoint, ключи и настройки чужих моделей — по-прежнему скрыты.
        for forbidden in ("base_url", "api_key", "api_key_encrypted",
                          "max_tokens", "supports_vision", "supports_think"):
            self.assertNotIn(forbidden, row)

class UserModelPublicModerationTests(TestCase):
    """Публикация «для всех» — только после одобрения суперюзером."""

    def setUp(self):
        from ai.models import AIUserModel
        User = get_user_model()
        self.owner = User.objects.create_user(username="mod-owner", password="x")
        self.other = User.objects.create_user(username="mod-other", password="x")
        self.superuser = User.objects.create_superuser(
            username="mod-su", password="x", email="mod-su@t.com",
        )
        self.model = AIUserModel.objects.create(
            user=self.owner, title="Модерация", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m", base_url="https://api.openai.com/v1",
        )
        self.key = f"User_{self.model.pk}"

    def _payload(self, **overrides):
        payload = {
            "id": self.model.pk, "title": "Модерация", "provider": "openai",
            "model_id": "m", "max_tokens": 8000, "is_active": True,
        }
        payload.update(overrides)
        return payload

    def test_pending_is_not_public_for_anyone_else(self):
        from ai.services.user_models import (
            find_user_model, public_user_models_for, set_user_model_access,
        )
        ok, message = set_user_model_access(
            self.owner, self.model.pk, public_request=True,
        )
        self.assertTrue(ok, message)
        self.model.refresh_from_db()
        self.assertFalse(self.model.is_public)
        self.assertTrue(self.model.public_requested)
        self.assertIsNone(find_user_model(self.other, self.key))
        self.assertEqual(public_user_models_for(self.other), [])

    def test_superuser_approves_publication(self):
        from ai.services.user_models import (
            find_user_model, public_status_for, set_user_model_access,
        )
        set_user_model_access(self.owner, self.model.pk, public_request=True)
        ok, message = set_user_model_access(self.superuser, self.model.pk, is_public=True)
        self.assertTrue(ok, message)
        self.model.refresh_from_db()
        self.assertTrue(self.model.is_public)
        self.assertFalse(self.model.public_requested)
        self.assertEqual(self.model.public_reviewed_by_id, self.superuser.pk)
        self.assertIsNotNone(self.model.public_reviewed_at)
        self.assertEqual(public_status_for(self.model), "public")
        self.assertIsNotNone(find_user_model(self.other, self.key))

    def test_superuser_rejects_and_owner_can_request_again(self):
        from ai.services.user_models import set_user_model_access
        set_user_model_access(self.owner, self.model.pk, public_request=True)
        ok, message = set_user_model_access(self.superuser, self.model.pk, is_public=False)
        self.assertTrue(ok, message)
        self.model.refresh_from_db()
        self.assertFalse(self.model.is_public)
        self.assertFalse(self.model.public_requested)
        self.assertIsNotNone(self.model.public_reviewed_at)
        self.assertEqual(self.model.public_reviewed_by_id, self.superuser.pk)

        ok, message = set_user_model_access(
            self.owner, self.model.pk, public_request=True,
        )
        self.assertTrue(ok, message)
        self.model.refresh_from_db()
        self.assertTrue(self.model.public_requested)
        self.assertIsNone(self.model.public_reviewed_at)
        self.assertIsNone(self.model.public_reviewed_by_id)

    def test_config_change_revokes_existing_publication(self):
        from ai.services.user_models import save_user_model, set_user_model_access
        set_user_model_access(self.superuser, self.model.pk, is_public=True)
        ok, message, _ = save_user_model(self.owner, self._payload(model_id="changed"))
        self.assertTrue(ok, message)
        self.model.refresh_from_db()
        self.assertFalse(self.model.is_public)
        self.assertFalse(self.model.public_requested)
        self.assertIsNone(self.model.public_reviewed_at)
        self.assertIsNone(self.model.public_reviewed_by_id)

    def test_owner_is_forbidden_to_approve_own_model(self):
        from ai.services.user_models import set_user_model_access
        ok, message = set_user_model_access(self.owner, self.model.pk, is_public=True)
        self.assertFalse(ok)
        self.assertIn("суперпользователь", message)
        self.model.refresh_from_db()
        self.assertFalse(self.model.is_public)

class UserModelJournalHelpersTests(TestCase):
    """Журнал запросов: личные модели показываются и фильтруются по-человечески."""

    def setUp(self):
        from ai.models import AIUserModel
        User = get_user_model()
        self.owner = User.objects.create_user(
            username="log-owner", password="x", first_name="Иван", last_name="Тестов",
        )
        self.model = AIUserModel.objects.create(
            user=self.owner, title="Личная Qwen", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="qwen-local",
        )
        self.key = f"User_{self.model.pk}"

    def test_raw_key_is_rendered_as_readable_label(self):
        from ai.services.user_models import format_model_names
        text = format_model_names([self.key])
        self.assertIn("Личная Qwen", text)
        self.assertIn("Иван Тестов", text)
        self.assertIn("(личная)", text)
        self.assertNotIn(self.key, text)

    def test_deleted_model_key_is_not_raw(self):
        from ai.services.user_models import format_model_names
        self.model.delete()
        text = format_model_names([self.key])
        self.assertIn("удалённая личная модель", text)

    def test_filter_choices_include_user_models(self):
        from ai.services.user_models import user_model_filter_choices
        choices = user_model_filter_choices()
        row = next(item for item in choices if item["key"] == self.key)
        self.assertIn("Личная Qwen", row["title"])

    def test_journal_row_uses_readable_label(self):
        from ai.admin.request_logs import build_log_table_row
        log = AIRequestLog.objects.create(
            user=self.owner, model_names=[self.key], message="привет",
            source=AIRequestLog.SOURCE_WEBSOCKET, sent_at=timezone.now(),
        )
        row = build_log_table_row(log)
        self.assertIn("Личная Qwen", row["model_display"])
        self.assertNotIn(self.key, row["model_display"])

class UserSearchTests(TestCase):
    """Поиск получателей доступа: DL-id точно, ФИО/логин подстрокой."""

    def setUp(self):
        from ai.models import ExternalDLAccount
        User = get_user_model()
        self.me = User.objects.create_user(username="search-me", password="x")
        self.alice = User.objects.create_user(
            username="user_101", password="x", first_name="Алиса",
            last_name="Иванова",
        )
        ExternalDLAccount.objects.create(
            user=self.alice, external_user_id="101", external_login="alice",
            external_first_name="Алиса", external_last_name="Иванова",
        )
        self.bob = User.objects.create_user(
            username="user_102", password="x", first_name="Bob", last_name="Petrov",
        )
        ExternalDLAccount.objects.create(
            user=self.bob, external_user_id="102", external_login="bob",
        )
        self.gone = User.objects.create_user(
            username="user_103", password="x", is_active=False,
        )

    def test_exact_dl_id(self):
        from ai.services.user_directory import search_users_for_sharing
        result = search_users_for_sharing("101", exclude_user=self.me)
        self.assertEqual([u["id"] for u in result], [self.alice.pk])
        self.assertEqual(result[0]["dl_id"], "101")
        self.assertIn("Алиса", result[0]["display"])

    def test_partial_dl_id_is_not_exact_match(self):
        from ai.services.user_directory import search_users_for_sharing
        # Числовой запрос — ТОЧНЫЙ DL-id, «10» не должен находить 101/102.
        self.assertEqual(search_users_for_sharing("10", exclude_user=self.me), [])

    def test_name_substring(self):
        from ai.services.user_directory import search_users_for_sharing
        # Латиница: SQLite в тестах не умеет регистронезависимый LIKE для
        # кириллицы (в проде — Postgres, там ILIKE работает и для неё).
        ids = [u["id"] for u in search_users_for_sharing("petr", exclude_user=self.me)]
        self.assertEqual(ids, [self.bob.pk])

    def test_short_text_query_returns_nothing(self):
        from ai.services.user_directory import search_users_for_sharing
        self.assertEqual(search_users_for_sharing("а", exclude_user=self.me), [])

    def test_inactive_and_self_excluded(self):
        from ai.services.user_directory import search_users_for_sharing
        ids = [u["id"] for u in search_users_for_sharing("user_", exclude_user=self.me)]
        self.assertNotIn(self.me.pk, ids)
        self.assertNotIn(self.gone.pk, ids)

    def test_response_has_no_private_fields(self):
        from ai.services.user_directory import search_users_for_sharing
        result = search_users_for_sharing("101", exclude_user=self.me)
        self.assertEqual(set(result[0]), {"id", "display", "dl_id"})

    def test_limit(self):
        from ai.services import user_directory
        with patch.object(user_directory, "MAX_SEARCH_RESULTS", 1):
            result = user_directory.search_users_for_sharing(
                "user_", exclude_user=self.me, limit=20,
            )
        self.assertEqual(len(result), 1)

class UniversalUserSearchTests(TestCase):
    """Универсальный поиск по человеку: id — ТОЧНО, ФИО — в любом порядке,
    инициалы — по началу слов (единый сервис ai/services/user_search.py)."""

    def setUp(self):
        from ai.models import ExternalDLAccount
        User = get_user_model()
        self.ivanov = User.objects.create_user(
            username="user_201", password="x",
            first_name="Ivan", last_name="Ivanov",
        )
        ExternalDLAccount.objects.create(
            user=self.ivanov, external_user_id="201", external_login="ivanov",
            external_first_name="Ivan", external_last_name="Ivanov",
        )
        self.petrov = User.objects.create_user(
            username="user_202", password="x",
            first_name="Petr", last_name="Petrov",
        )
        ExternalDLAccount.objects.create(
            user=self.petrov, external_user_id="202", external_login="petrov",
        )

    def _usernames(self, query):
        from ai.services.user_search import filter_users
        return set(
            filter_users(get_user_model().objects.all(), query)
            .values_list("username", flat=True)
        )

    def test_numeric_query_is_exact_id(self):
        # «20» — не подстрока: иначе находились бы 201 и 202.
        self.assertEqual(self._usernames("20"), set())
        self.assertEqual(self._usernames("201"), {"user_201"})

    def test_id_prefix_query_is_exact_id(self):
        """Форма id_12345 равнозначна точному id: без подстановок-подстрок."""
        self.assertEqual(self._usernames("id_201"), {"user_201"})
        self.assertEqual(self._usernames("ID_201"), {"user_201"})
        self.assertEqual(self._usernames("id_999999"), set())
        # Токен id_<id> распознаётся и в многословном запросе.
        self.assertEqual(self._usernames("Ivanov id_201"), {"user_201"})

    def test_full_name_any_word_order(self):
        self.assertEqual(self._usernames("Ivanov Ivan"), {"user_201"})
        self.assertEqual(self._usernames("Ivan Ivanov"), {"user_201"})

    def test_initials_match_word_prefixes(self):
        self.assertEqual(self._usernames("Ivanov I."), {"user_201"})
        # Инициал «P» у Петрова — это имя Petr, но не Ivanov.
        self.assertEqual(self._usernames("Ivanov P."), set())

    def test_flat_text_numeric_is_exact(self):
        from ai.services.user_search import flat_text_q
        from ai.models import AIRequestLog
        log = AIRequestLog.objects.create(
            user=self.ivanov, source="chat", mode="solve", message="m",
            sent_at=timezone.now(), external_user_id="201",
            username="user_201", user_full_name="Ivanov Ivan",
        )
        ids = AIRequestLog.objects.filter(
            flat_text_q(("external_user_id",), "20")
        ).values_list("id", flat=True)
        self.assertNotIn(log.id, set(ids))
        ids = AIRequestLog.objects.filter(
            flat_text_q(("external_user_id",), "201")
        ).values_list("id", flat=True)
        self.assertEqual(set(ids), {log.id})

    def test_flat_user_q_resolves_initials_through_user_table(self):
        """Денормализованное ФИО («Ivanov Ivan») находится и по «Ivanov I.»:
        инициал разрешается через User, а не строкой journal'а."""
        from ai.services.user_search import flat_user_q
        from ai.models import AIRequestLog
        log = AIRequestLog.objects.create(
            user=self.ivanov, source="chat", mode="solve", message="m",
            sent_at=timezone.now(), external_user_id="201",
            username="user_201", user_full_name="Ivanov Ivan",
        )
        fields = ("external_user_id", "username", "user_full_name")
        q = flat_user_q(fields, "Ivanov I.")
        self.assertEqual(set(AIRequestLog.objects.filter(q).values_list("id", flat=True)), {log.id})
        # Чужой инициал — не совпадение.
        self.assertFalse(AIRequestLog.objects.filter(flat_user_q(fields, "Ivanov P.")).exists())

    def test_identity_matches(self):
        from ai.services.user_search import identity_matches
        self.assertTrue(identity_matches("", texts=("Ivanov Ivan",)))
        self.assertTrue(identity_matches("Ivan Ivanov", texts=("Ivanov Ivan",)))
        self.assertTrue(identity_matches("Ivanov I.", texts=("Ivanov Ivan",)))
        self.assertFalse(identity_matches("Ivanov P.", texts=("Ivanov Ivan",)))
        self.assertTrue(identity_matches("201", ids=("201",)))
        self.assertFalse(identity_matches("20", ids=("201",)))
        self.assertTrue(identity_matches("id_201", ids=("201",)))
        self.assertFalse(identity_matches("id_20", ids=("201",)))

    def test_user_identity_resolve(self):
        from ai.services.user_search import UserIdentity
        identity = UserIdentity.resolve("Ivanov Ivan")
        self.assertIn(self.ivanov.pk, identity.pks)
        self.assertIn("user_201", identity.usernames)
        self.assertIn("201", identity.dl_ids)
        self.assertTrue(identity.contains(external_id="201"))
        self.assertFalse(identity.contains(pk=self.petrov.pk))

class UniversalUserSearchAdminTests(TestCase):
    """Миксин changelist'а: универсальный запрос объединяется со штатным
    search_fields и работает по связям (owner/editors) и плоским полям."""

    def setUp(self):
        from ai.models import ExternalDLAccount, Prompt
        User = get_user_model()
        self.ivanov = User.objects.create_user(
            username="user_301", password="x",
            first_name="Ivan", last_name="Ivanov",
        )
        ExternalDLAccount.objects.create(
            user=self.ivanov, external_user_id="301", external_login="ivanov",
            external_first_name="Ivan", external_last_name="Ivanov",
        )
        self.petrov = User.objects.create_user(
            username="user_302", password="x",
            first_name="Petr", last_name="Petrov",
        )
        ExternalDLAccount.objects.create(
            user=self.petrov, external_user_id="302", external_login="petrov",
        )
        self.owned = Prompt.objects.create(prompt_name_ru="owned", owner=self.ivanov)
        self.edited = Prompt.objects.create(prompt_name_ru="edited", owner=self.petrov)
        self.edited.editors.add(self.ivanov)
        self.other = Prompt.objects.create(prompt_name_ru="other", owner=self.petrov)

    def _prompt_search(self, term):
        from ai.admin.models import PromptAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import Prompt
        request = RequestFactory().get("/ai/admin/ai/prompt/", {"q": term})
        request.user = self.ivanov
        admin_obj = PromptAdmin(Prompt, ai_admin_site)
        results, _ = admin_obj.get_search_results(request, Prompt.objects.all(), term)
        return set(results.values_list("prompt_name_ru", flat=True))

    def test_owner_and_editor_relations(self):
        self.assertIn("owned", self._prompt_search("Ivanov Ivan"))
        self.assertIn("edited", self._prompt_search("Ivanov Ivan"))
        self.assertNotIn("other", self._prompt_search("Ivanov Ivan"))

    def test_numeric_query_is_exact_user(self):
        self.assertEqual(self._prompt_search("302"), {"edited", "other"})
        self.assertEqual(self._prompt_search("30"), set())

    def test_one_letter_query_does_not_drag_in_people(self):
        """«a» нет в названиях промптов, но есть в «Ivanov»: без минимальной
        длины универсальный поиск притащил бы все промпты Иванова."""
        self.assertEqual(self._prompt_search("a"), set())

    def test_flat_fields_admin(self):
        """Плоские поля DL-аккаунта: инициалы «Ivanov I.» штатный поиск не
        находит (icontains «I.»), а универсальный — да (через таблицу User)."""
        from ai.admin.models import ExternalDLAccountAdmin
        from ai.admin.site import ai_admin_site
        from ai.models import ExternalDLAccount
        request = RequestFactory().get("/ai/admin/ai/externaldlaccount/", {"q": "Ivanov I."})
        request.user = self.ivanov
        admin_obj = ExternalDLAccountAdmin(ExternalDLAccount, ai_admin_site)
        results, _ = admin_obj.get_search_results(
            request, ExternalDLAccount.objects.all(), "Ivanov I.",
        )
        self.assertEqual(set(results.values_list("external_user_id", flat=True)), {"301"})

class UserModelClientAccessViewTests(TestCase):
    """Клиентский эндпоинт доступа: гейт страницы, владелец/чужой."""

    def setUp(self):
        from ai.models import AIUserModel
        self.factory = RequestFactory()
        User = get_user_model()
        self.owner = User.objects.create_user(username="cli-owner", password="x")
        self.other = User.objects.create_user(username="cli-other", password="x")
        self.model = AIUserModel.objects.create(
            user=self.owner, title="Моя", provider=AIUserModel.PROVIDER_OPENAI,
            model_id="m",
        )

    def _post(self, user, payload, external_id="777"):
        from ai.views import my_model_access_view
        request = self.factory.post(
            "/ai/my-models/access/", data=json.dumps(payload),
            content_type="application/json",
        )
        request.user = user
        request.session = {}
        request.COOKIES = {}
        with patch("ai.views.get_external_user_id_from_request",
                   return_value=external_id):
            return my_model_access_view(request)

    def test_owner_requests_publication(self):
        response = self._post(self.owner, {"id": self.model.pk,
                                           "public_request": True,
                                           "shared_with": []})
        self.assertEqual(response.status_code, 200)
        self.model.refresh_from_db()
        self.assertFalse(self.model.is_public)
        self.assertTrue(self.model.public_requested)

    def test_owner_cannot_publish_directly(self):
        response = self._post(self.owner, {"id": self.model.pk, "is_public": True,
                                           "shared_with": []})
        self.assertEqual(response.status_code, 400)
        self.model.refresh_from_db()
        self.assertFalse(self.model.is_public)
        self.assertFalse(self.model.public_requested)

    def test_foreign_private_model_is_not_found(self):
        response = self._post(self.other, {"id": self.model.pk, "is_public": True,
                                           "shared_with": []})
        self.assertEqual(response.status_code, 404)
        self.model.refresh_from_db()
        self.assertFalse(self.model.is_public)

    def test_forbidden_without_page_access(self):
        response = self._post(self.owner, {"id": self.model.pk, "is_public": True},
                              external_id="")
        self.assertEqual(response.status_code, 403)

    def test_search_endpoint_returns_brief(self):
        from ai.views import my_model_search_users_view
        request = self.factory.get("/ai/my-models/search-users/", {"q": "cli-other"})
        request.user = self.owner
        request.session = {}
        request.COOKIES = {}
        with patch("ai.views.get_external_user_id_from_request", return_value="777"):
            response = my_model_search_users_view(request)
        self.assertEqual(response.status_code, 200)
        data = json.loads(response.content)
        self.assertEqual([u["id"] for u in data["users"]], [self.other.pk])
        self.assertEqual(set(data["users"][0]), {"id", "display", "dl_id"})
