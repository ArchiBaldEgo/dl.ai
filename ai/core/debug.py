# ai/core/debug.py
"""
Всё что связано с локальным запуском, тестированием:
Проверка на debug
"""
import os
from functools import wraps
import logging


logger = logging.getLogger(__name__)


def _env_flag(name: str, default: bool = False) -> bool:
  """Читает булев флаг из окружения так же, как DjangoTest/settings.py.

  Раньше здесь было `DEBUG = os.getenv("DEBUG")` — при `DEBUG=0` в .env
  это строка "0", а `if not is_debug()` на непустой строке даёт False:
  декоратор not_debug_only НЕ пропускал отправку писем в проде. Теперь
  поддерживаются 0/1/true/false/yes/no/on/off, регистр не важен.
  """
  raw = os.getenv(name, "").strip().lower()
  if not raw:
      return default
  return raw in {"1", "true", "yes", "y", "on"}


def is_debug() -> bool:
  """True — локальная разработка (DEBUG=1/true/yes/on в окружении)."""
  return _env_flag("DEBUG")


# local only.
# Запрещает исполнение в не debug среде.
def debug_only(func):
  @wraps(func)
  def wrapper(*args, **kwargs):
    if not is_debug():
      logger.info(f"[debug]  debug.py:debug_only blocked {func.__module__}:{func.__qualname__}")
      return
    return func(*args, **kwargs)
  return wrapper

# production only.
# Разрешает исполнение только в проде
def not_debug_only(func):
  @wraps(func)
  def wrapper(*args, **kwargs):
    if is_debug():
      logger.info(f"[debug]  debug.py:not_debug_only blocked {func.__module__}:{func.__qualname__}")
      return
    return func(*args, **kwargs)
  return wrapper
