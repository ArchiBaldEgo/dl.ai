"""Settings for running tests locally without a Docker database."""
from DjangoTest.settings import *  # noqa: F401,F403

SECRET_KEY = "test-secret-key-not-for-production-use-only"

# Тестовый клиент ходит по HTTP. В prod-настройках (DEBUG=0 и без .env)
# SECURE_SSL_REDIRECT=True, и вместо ответа view приходит 301 на HTTPS.
# В тестах редирект выключаем, чтобы локальный прогон совпадал с CI.
SECURE_SSL_REDIRECT = False

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': BASE_DIR / 'test_db.sqlite3',
    }
}

# Disable background schedulers during tests
START_MODEL_HEALTH_SCHEDULER = False
AI_DISABLE_HEALTH_SCHEDULER = "1"

# Автовосстановление пулов в сьюте должно быть детерминированно ВКЛЮЧЕНО
# (дефолт прежних settings): AutorecoveryTests проверяют и путь «вкл», и
# конкретные off-кейсы через @override_settings. Без пина деривация локального
# режима (нет прокси → setdefault "0", ai/core/env_mode.py) ломало бы путь «вкл».
AI_WEB_DEEPSEEK_AUTORECOVERY = True
AI_WEB_KIMI_AUTORECOVERY = True

# Тесты с обычными settings читают локальный .env через load_dotenv
# (DjangoTest/settings.py) — dev-bypass аутентификации должен быть выключен,
# иначе без-DLSID тесты middleware провижинят fake-юзера вместо 302.
# Присваиваем напрямую в os.environ (middleware читает os.getenv per-request).
import os
os.environ["AI_DEV_AUTH_BYPASS"] = "0"

# В web-контейнере docker-compose выставляет AI_*_WORKER=1 (рядом работают
# worker-контейнеры). Тесты runner'ов ждут inline-исполнение, поэтому в
# тестовом процессе worker-режим по умолчанию ВЫКЛЮЧЕН. Тесты, которым он
# нужен, включают флаг сами (patch.dict, см. PromptLabExecutorFallbackTests).
for _worker_flag in (
    "AI_PROMPT_LAB_WORKER", "AI_ARM_WORKER", "AI_CHECK_AI_WORKER",
):
    os.environ[_worker_flag] = "0"

# Ensure channels layer is in-memory for tests
CHANNEL_LAYERS = {
    'default': {
        'BACKEND': 'channels.layers.InMemoryChannelLayer',
    }
}

# Use LocMem cache for tests so Redis is not required.
CACHES = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
    }
}

# Производительные кэши (ai/services/cache_epochs.py) в сюите выключены:
# LocMem живёт между тестами, и записи, созданные в тесте и откаченные
# TestCase'ом в конце, «протекали» бы в следующий тест до истечения TTL.
# Тесты самого кэширования включают его через override_settings.
AI_PERF_CACHE_TTL = 0
