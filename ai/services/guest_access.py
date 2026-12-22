"""Гостевой вход на dl.ai без авторизации на dl.gsu.by.

Браузер без cookie ``DLSID`` получает локального Django-пользователя
``guest_<hex>`` и долгоживущий токен в cookie ``ai_guest_token`` (в БД —
только sha256). Токен позволяет вернуться к тому же гостю после потери
сессии/перезапуска браузера; глобальный тумблер
``AIAppSettings.guest_access_enabled`` и блокировка отдельной учётки
управляются из админки.

Не путать с ``ai/admin/guest_mode.py`` — это режим «Посмотреть как…».

DL-инварианты: гостю НЕЛЬЗЯ давать ``external_session_id`` или fake
``userId`` — DL-функции должны честно получать «нет DLSID». При входе гостя
всё DL-наследство прежней сессии вычищается.
"""

import hashlib
import ipaddress
import logging
import os
import secrets
import time

from django.conf import settings
from django.contrib.auth import get_user_model, login
from django.db import transaction
from django.middleware import csrf
from django.utils import timezone

from ..models import AIAppSettings, GuestAccessAccount

logger = logging.getLogger(__name__)

#: Cookie с долгоживущим токеном гостя (в БД хранится только хэш).
GUEST_COOKIE_NAME = "ai_guest_token"
#: Маркер гостевой сессии: pk профиля GuestAccessAccount.
GUEST_SESSION_KEY = "ai_guest_account_pk"
#: Когда последний раз обновляли last_seen (throttle, unix time).
GUEST_LAST_SEEN_SESSION_KEY = "ai_guest_last_seen"
#: sha256 DLSID, который dl.gsu.by уже отверг (401), а гостевой режим включён.
#: Пока браузер присылает ту же протухшую cookie, не дёргаем dl.gsu.by на
#: каждом запросе — сразу идём гостевой веткой. Смена DLSID (вход на DL)
#: автоматически снимает совпадение.
GUEST_IGNORED_DLSID_SESSION_KEY = "ai_ignored_dlsid_hash"

_DEFAULT_COOKIE_MAX_AGE = 60 * 60 * 24 * 30  # 30 дней
_LAST_SEEN_THROTTLE_SECONDS = 300

#: Ключи сессии, которые относятся к DL-identity. Для гостя их быть не должно:
#: иначе DL API получит чужой/протухший DLSID, а WS-гейты увидят чужой user_info.
_EXTERNAL_SESSION_KEYS = (
    "external_session_id",
    "external_user_info",
    "external_user_info_fetched_at",
    "ai_provisioned_external_id",
    "ai_provisioned_user_pk",
    "admin_fresh_auth",
)


def guest_access_enabled() -> bool:
    """Включён ли гостевой вход (fail closed при ошибке БД)."""
    try:
        return bool(getattr(AIAppSettings.get_solo(), "guest_access_enabled", False))
    except Exception:
        logger.warning("Failed to read guest access setting", exc_info=True)
        return False


def _hash_token(token: str) -> str:
    return hashlib.sha256(str(token or "").encode("utf-8")).hexdigest()


def is_guest_request(request) -> bool:
    """Текущий запрос принадлежит гостевой учётке (по маркеру сессии)."""
    user = getattr(request, "user", None)
    if not user or not getattr(user, "is_authenticated", False):
        return False
    session = getattr(request, "session", None)
    if session is None:
        return False
    try:
        return session.get(GUEST_SESSION_KEY) == user.pk
    except Exception:
        return False


def dlsid_is_ignored(request, session_id: str) -> bool:
    """Этот DLSID уже отвергнут, а гостевой режим тогда позволил войти."""
    session = getattr(request, "session", None)
    if session is None or not session_id:
        return False
    try:
        return session.get(GUEST_IGNORED_DLSID_SESSION_KEY) == _hash_token(session_id)
    except Exception:
        return False


def remember_ignored_dlsid(request, session_id: str) -> None:
    """Запомнить протухший DLSID, чтобы не ходить с ним в dl.gsu.by каждый раз."""
    session = getattr(request, "session", None)
    if session is None or not session_id:
        return
    session[GUEST_IGNORED_DLSID_SESSION_KEY] = _hash_token(session_id)
    session.modified = True


def forget_ignored_dlsid(request) -> None:
    session = getattr(request, "session", None)
    if session is not None and GUEST_IGNORED_DLSID_SESSION_KEY in session:
        del session[GUEST_IGNORED_DLSID_SESSION_KEY]
        session.modified = True


def _profile_from_session(request) -> GuestAccessAccount | None:
    user = getattr(request, "user", None)
    session = getattr(request, "session", None)
    if session is None or user is None or not getattr(user, "is_authenticated", False):
        return None
    if session.get(GUEST_SESSION_KEY) != user.pk:
        return None
    return (
        GuestAccessAccount.objects
        .select_related("user")
        .filter(user_id=user.pk)
        .first()
    )


def _profile_from_cookie(request) -> GuestAccessAccount | None:
    token = request.COOKIES.get(GUEST_COOKIE_NAME)
    if not token:
        return None
    return (
        GuestAccessAccount.objects
        .select_related("user")
        .filter(token_hash=_hash_token(token))
        .first()
    )


def resolve_guest(request) -> tuple[GuestAccessAccount | None, str | None]:
    """Найти гостя: сначала быстрый сессионный маркер, затем cookie.

    Возвращает ``(profile, token)``; ``token`` непустой только при
    восстановлении по cookie — его нужно перевыставить в ответе, чтобы
    продлить срок жизни cookie.
    """
    profile = _profile_from_session(request)
    if profile is not None:
        return profile, None
    profile = _profile_from_cookie(request)
    if profile is not None:
        return profile, request.COOKIES.get(GUEST_COOKIE_NAME)
    return None, None


def _unique_username() -> str:
    User = get_user_model()
    for _ in range(10):
        candidate = f"guest_{secrets.token_hex(6)}"
        if not User.objects.filter(username=candidate).exists():
            return candidate
    return f"guest_{secrets.token_hex(12)}"


def _client_ip(request) -> str | None:
    """IP для админского контекста. Принимаем только валидный адрес."""
    forwarded = (request.META.get("HTTP_X_FORWARDED_FOR") or "").split(",")[0].strip()
    for candidate in (forwarded, request.META.get("REMOTE_ADDR") or ""):
        if not candidate:
            continue
        try:
            ipaddress.ip_address(candidate)
            return candidate
        except ValueError:
            continue
    return None


def create_guest(request) -> tuple[GuestAccessAccount, str]:
    """Создать гостевого пользователя, профиль и токен браузера."""
    token = secrets.token_urlsafe(32)
    User = get_user_model()
    user = User(username=_unique_username(), first_name="Гость")
    user.set_unusable_password()
    with transaction.atomic():
        user.save()
        profile = GuestAccessAccount.objects.create(
            user=user,
            token_hash=_hash_token(token),
            last_seen_at=timezone.now(),
            last_ip=_client_ip(request),
        )
    # Baseline «Пользователи» — как у обычного нового пользователя dl.gsu.by.
    try:
        from ..admin.permissions import add_user_to_builtin_ai_group
        add_user_to_builtin_ai_group(user)
    except Exception:
        logger.exception("Failed to add guest %s to builtin AI group", user.username)
    return profile, token


def clear_external_session_keys(session) -> None:
    """Удалить DL-наследство сессии (переход DL → гость)."""
    if session is None:
        return
    changed = False
    for key in _EXTERNAL_SESSION_KEYS:
        if key in session:
            del session[key]
            changed = True
    if changed:
        session.modified = True


def clear_guest_session(request) -> None:
    """Убрать маркеры гостя из сессии (cookie не трогаем)."""
    session = getattr(request, "session", None)
    if session is None:
        return
    changed = False
    for key in (GUEST_SESSION_KEY, GUEST_LAST_SEEN_SESSION_KEY):
        if key in session:
            del session[key]
            changed = True
    if changed:
        session.modified = True


def login_guest(request, profile: GuestAccessAccount) -> None:
    """Привязать сессию к гостю, очистив DL-ключи и выставив маркеры."""
    session = getattr(request, "session", None)
    clear_external_session_keys(session)
    current_user = getattr(request, "user", None)
    if (
        not getattr(current_user, "is_authenticated", False)
        or current_user.pk != profile.user_id
    ):
        login(request, profile.user, backend="django.contrib.auth.backends.ModelBackend")
        csrf.rotate_token(request)
    if session is not None and session.get(GUEST_SESSION_KEY) != profile.user_id:
        # Не трогаем сессию на каждом запросе: гость с уже выставленным
        # маркером иначе писал бы DB-сессию при каждом HTTP-запросе, а
        # last_seen поддерживает touch_last_seen (с троттлингом).
        session[GUEST_SESSION_KEY] = profile.user_id
        session.modified = True
    # Для AIAdminSite._session_matches_external_id: гость не должен пройти
    # проверку по внешнему id даже при ?uid=...
    request._ai_provisioned_user = profile.user


def touch_last_seen(profile: GuestAccessAccount, request) -> None:
    """Обновить last_seen/last_ip не чаще раза в 5 минут."""
    session = getattr(request, "session", None)
    now = time.time()
    last = 0.0
    if session is not None:
        try:
            last = float(session.get(GUEST_LAST_SEEN_SESSION_KEY) or 0)
        except (TypeError, ValueError):
            last = 0.0
    if now - last < _LAST_SEEN_THROTTLE_SECONDS:
        return
    try:
        GuestAccessAccount.objects.filter(pk=profile.pk).update(
            last_seen_at=timezone.now(),
            last_ip=_client_ip(request),
        )
    except Exception:
        logger.warning("Failed to update guest last_seen", exc_info=True)
        return
    if session is not None:
        try:
            session[GUEST_LAST_SEEN_SESSION_KEY] = now
            session.modified = True
        except Exception:
            logger.debug("Failed to store guest last_seen in session", exc_info=True)


def _cookie_max_age() -> int:
    try:
        return int(os.getenv("AI_GUEST_COOKIE_MAX_AGE", str(_DEFAULT_COOKIE_MAX_AGE)))
    except (TypeError, ValueError):
        return _DEFAULT_COOKIE_MAX_AGE


def set_guest_cookie(response, token: str) -> None:
    response.set_cookie(
        GUEST_COOKIE_NAME,
        token,
        max_age=_cookie_max_age(),
        # Зеркалим session-cookie, чтобы гость и сессия жили на одном хосте/пути.
        path=getattr(settings, "SESSION_COOKIE_PATH", "/ai/") or "/ai/",
        domain=getattr(settings, "SESSION_COOKIE_DOMAIN", None),
        httponly=True,
        samesite=getattr(settings, "SESSION_COOKIE_SAMESITE", "Lax") or "Lax",
        secure=bool(getattr(settings, "SESSION_COOKIE_SECURE", False)),
    )


def block_guest(profile: GuestAccessAccount) -> None:
    """Заблокировать гостя: профиль + неактивный Django-пользователь."""
    now = timezone.now()
    GuestAccessAccount.objects.filter(pk=profile.pk).update(blocked_at=now)
    User = get_user_model()
    User.objects.filter(pk=profile.user_id).update(is_active=False)
    profile.blocked_at = now
    profile.user.is_active = False


def unblock_guest(profile: GuestAccessAccount) -> None:
    GuestAccessAccount.objects.filter(pk=profile.pk).update(blocked_at=None)
    User = get_user_model()
    User.objects.filter(pk=profile.user_id).update(is_active=True)
    profile.blocked_at = None
    profile.user.is_active = True
